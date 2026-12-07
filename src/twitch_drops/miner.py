"""
Continuous Twitch Drops background miner daemon.
Lightweight, zero-telemetry, streamless execution using Python standard library.
Ensures watching strictly 1 stream at a time under the user's authentic account.
Supports ordered Mining Queue (1 active stream at a time + automatic queue advance upon completion).
"""

import atexit
import json
import logging
import os
import random
import signal
import sys
import time
import urllib.request
import urllib.error
from typing import Any, Dict, List, Optional, Set

from .activity_logger import log_event
from .browser_watcher import HeadlessBrowserWatcher
from .pubsub import TwitchPubSubWatcher
from .twitch_api import (
    TwitchClient,
    extract_game_name,
    is_campaign_expired,
    is_timestamp_expired,
    save_inventory_cache,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(BASE_DIR, "data")
STATUS_FILE = os.path.join(DATA_DIR, "miner_status.json")
CONFIG_FILE = os.path.join(DATA_DIR, "mining_config.json")
PID_FILE = os.path.join(DATA_DIR, "miner.pid")
CLAIM_REQUEST_FILE = os.path.join(DATA_DIR, "claim_request.json")
_DEFAULT_DATA_DIR = DATA_DIR
_DEFAULT_CLAIM_REQUEST_FILE = CLAIM_REQUEST_FILE

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] (TwitchDrops) %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("drops_miner")


from .process_guard import acquire_pid_lock, release_pid_lock, is_pid_alive


def load_mining_config() -> Dict[str, Any]:
    """Load mining preferences and ordered queue (strictly 1 mined at a time, advancing through queue)."""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    raw_queue = data.get("queue")
                    if not isinstance(raw_queue, list):
                        raw_queue = data.get("activated_games", [])
                    seen = set()
                    clean_queue = []
                    for g in raw_queue:
                        if isinstance(g, str) and g.strip():
                            gs = g.strip()
                            if gs.lower() not in seen:
                                seen.add(gs.lower())
                                clean_queue.append(gs)
                    raw_excluded = data.get("excluded_channels") or []
                    clean_excluded = [
                        str(ch).lower().strip()
                        for ch in (raw_excluded if isinstance(raw_excluded, list) else [])
                        if ch and str(ch).strip()
                    ]
                    pref_ch = str(data.get("preferred_channel") or "").lower().strip()
                    return {
                        "mode": data.get("mode", "default"),
                        "queue": clean_queue,
                        "activated_games": clean_queue,
                        "selected_game": clean_queue[0] if clean_queue else "",
                        "excluded_channels": clean_excluded,
                        "preferred_channel": pref_ch,
                        "updated_at": data.get("updated_at", 0),
                    }
        except Exception:
            pass
    return {
        "mode": "default",
        "queue": [],
        "activated_games": [],
        "selected_game": "",
        "excluded_channels": [],
        "preferred_channel": "",
        "updated_at": 0,
    }


def remove_from_mining_queue(game_name: str) -> Dict[str, Any]:
    """Remove a completed game from the mining queue on disk and return the updated config."""
    cfg = load_mining_config()
    if not game_name:
        return cfg
    target_low = game_name.strip().lower()
    old_queue = cfg.get("queue", [])
    new_queue = [
        g for g in old_queue
        if g.lower() != target_low and g.lower() not in target_low and target_low not in g.lower()
    ]
    if len(new_queue) == len(old_queue):
        return cfg
    now_ts = time.time()
    new_cfg = {
        "mode": cfg.get("mode", "default"),
        "queue": new_queue,
        "activated_games": new_queue,
        "selected_game": new_queue[0] if new_queue else "",
        "updated_at": now_ts,
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(new_cfg, f, indent=2)
    except Exception as e:
        logger.debug("Could not update mining queue file: %s", e)
    return new_cfg


def save_miner_status(status_dict: Dict[str, Any]):
    """Persist current stream status to disk for dashboard telemetry."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(status_dict, f, indent=2)
    except Exception as e:
        logger.debug("Could not write miner status: %s", e)


class DropsMiner:
    def __init__(
        self,
        auth_token: str,
        priority_games: Optional[List[str]] = None,
        webhook_url: Optional[str] = None,
    ):
        self.client = TwitchClient(auth_token=auth_token)
        seen = set()
        clean_prio = []
        for g in (priority_games or []):
            if isinstance(g, str) and g.strip():
                gs = g.strip()
                if gs.lower() not in seen:
                    seen.add(gs.lower())
                    clean_prio.append(gs)
        self.priority_games = clean_prio
        self.webhook_url = webhook_url
        self.running = False
        self.current_stream: Optional[Dict[str, Any]] = None
        self.last_campaign_refresh: float = 0.0
        self.failed_claim_ids: set = set()
        self.failed_claim_counts: Dict[str, int] = {}
        self.last_inventory: Dict[str, Any] = {}
        self.last_config_sig: Optional[tuple] = None
        self._allow_token_reload: bool = False
        # Track channels that failed to increase drop progress within 5 mins (login.lower() -> timestamp)
        self.unproductive_channels: Dict[str, float] = {}
        self.unproductive_cooldown_secs: float = 1800.0  # 30 minutes cooldown before retrying a stalled channel
        # Channels that completed a full 1-hour cycle (rotated to watch different live streamers)
        self.rotated_channels: Dict[str, float] = {}
        self.rotated_cooldown_secs: float = 300.0  # 5 minutes rotation cooldown before repeating same channel
        # Campaigns that failed to gain progress across multiple channels in a row (e.g., badge-gated Evolutions)
        self.campaign_stall_counts: Dict[str, int] = {}
        self.stalled_campaigns: Dict[str, float] = {}
        self.stalled_campaign_cooldown_secs: float = 1800.0
        try:
            env_cycle_mins = int(os.environ.get("TWITCH_STREAM_CYCLE_MINS", "120"))
        except Exception:
            env_cycle_mins = 120
        self.stream_cycle_minutes: int = max(5, min(180, env_cycle_mins))
        try:
            env_check_mins = int(os.environ.get("TWITCH_PROGRESS_CHECK_MINS", "8"))
        except Exception:
            env_check_mins = 8
        self.progress_check_minutes: int = max(2, min(30, env_check_mins))
        self.last_inventory_time: float = 0.0
        self.inventory_interval_secs: float = 900.0  # 15m scheduled interval
        self.claim_backoff: Dict[str, float] = {}    # drop_id -> next allowed claim time
        self.browser_watcher = HeadlessBrowserWatcher()
        self.pubsub_watcher = TwitchPubSubWatcher(user_agent=getattr(self.client, "user_agent", None))
        self._last_session_ctx: Optional[Dict[str, Any]] = None

    def _get_claim_request_file(self) -> str:
        """Return claim_request.json path, honoring either CLAIM_REQUEST_FILE or DATA_DIR patches."""
        if CLAIM_REQUEST_FILE != _DEFAULT_CLAIM_REQUEST_FILE:
            return CLAIM_REQUEST_FILE
        if DATA_DIR != _DEFAULT_DATA_DIR:
            return os.path.join(DATA_DIR, "claim_request.json")
        return CLAIM_REQUEST_FILE

    def _bw_or_none(self, channel_login: str = "") -> Optional[Any]:
        """Return self.browser_watcher when actively watching, else None."""
        bw = getattr(self, "browser_watcher", None)
        if bw is None:
            return None
        try:
            is_watching_fn = getattr(bw, "is_watching", None)
            if callable(is_watching_fn):
                try:
                    watching = bool(is_watching_fn(channel_login)) if channel_login else bool(is_watching_fn())
                except TypeError:
                    fallback_arg = getattr(bw, "current_channel", "")
                    watching = bool(is_watching_fn()) if channel_login else bool(is_watching_fn(fallback_arg))
                if watching:
                    return bw
        except Exception:
            pass
        return None

    def _fetch_inventory(self) -> Dict[str, Any]:
        """Fetch inventory through active Chromium when watching, else via direct client."""
        bw = self._bw_or_none()
        if bw is not None:
            try:
                return self.client.get_inventory(browser_watcher=bw)
            except TypeError:
                return self.client.get_inventory()
        return self.client.get_inventory()

    def _fetch_drop_session(self, channel_id: str, channel_login: str = "") -> Dict[str, Any]:
        """Fetch DropCurrentSessionContext through active Chromium when watching, else direct client."""
        bw = self._bw_or_none(channel_login)
        if bw is not None:
            try:
                return self.client.get_drop_current_session(channel_id, channel_login, browser_watcher=bw)
            except TypeError:
                return self.client.get_drop_current_session(channel_id, channel_login)
        return self.client.get_drop_current_session(channel_id, channel_login)

    def _record_claimed_drop_to_inventory(
        self,
        drop_name: str,
        game_name: str,
        image_url: str = "",
    ) -> None:
        """Immediately record a newly claimed drop into data/twitch_inventory.json."""
        if "unittest" in sys.modules and DATA_DIR == _DEFAULT_DATA_DIR:
            return
        d_name = str(drop_name or "").strip()
        g_name = str(game_name or "Unknown").strip() or "Unknown"
        if not d_name:
            return
        inv_file = os.path.join(DATA_DIR, "twitch_inventory.json")
        existing: List[Dict[str, Any]] = []
        if os.path.exists(inv_file):
            try:
                with open(inv_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and isinstance(loaded.get("claimed_drops"), list):
                    existing = [x for x in loaded["claimed_drops"] if isinstance(x, dict)]
            except Exception:
                existing = []

        seen = {
            (str(x.get("game_name") or "").lower().strip(), str(x.get("name") or "").lower().strip())
            for x in existing
        }
        key = (g_name.lower(), d_name.lower())
        if key not in seen:
            existing.insert(
                0,
                {
                    "name": d_name,
                    "game_name": g_name,
                    "image_url": str(image_url or ""),
                    "last_awarded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
            )
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                tmp_path = f"{inv_file}.tmp.{os.getpid()}"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump({"claimed_drops": existing}, f, indent=2)
                os.replace(tmp_path, inv_file)
            except Exception as err:
                logger.debug("Could not update twitch_inventory.json: %s", err)

    def _persist_inventory_cache(self, session_ctx: Optional[Dict[str, Any]] = None) -> None:
        """Persist non-empty inventory/session context to shared disk cache for dashboard reads."""
        if isinstance(session_ctx, dict) and session_ctx:
            self._last_session_ctx = session_ctx
        sess_to_save = session_ctx if session_ctx else self._last_session_ctx
        if not self.last_inventory and not sess_to_save:
            return
        try:
            save_inventory_cache(self.last_inventory or {}, session_ctx=sess_to_save)
        except Exception as err:
            logger.debug("Could not persist inventory cache: %s", err)

    def _is_rate_limited(self, browser_active: bool = False) -> bool:
        """Return True if either TwitchClient or active Chromium browser is in rate-limit cooldown."""
        client_rl = False
        try:
            fn = getattr(self.client, "is_rate_limited", None)
            if callable(fn):
                res = fn()
                if isinstance(res, (bool, int)) and bool(res):
                    client_rl = True
        except Exception:
            client_rl = False

        browser_rl = False
        if browser_active:
            try:
                bw_fn = getattr(self.browser_watcher, "is_recently_rate_limited", None)
                if callable(bw_fn):
                    res = bw_fn()
                    if isinstance(res, (bool, int)) and bool(res):
                        browser_rl = True
            except Exception:
                browser_rl = False

        return client_rl or browser_rl

    def _rate_limit_cooldown_secs(self, browser_active: bool = False) -> int:
        """Return remaining Twitch API cooldown seconds."""
        rem = 0
        try:
            fn = getattr(self.client, "rate_limit_remaining", None)
            if callable(fn):
                val = fn()
                if isinstance(val, (int, float)):
                    rem = max(0, int(val))
        except Exception:
            rem = 0
        if rem > 0:
            return rem
        if browser_active:
            try:
                last_bw_rl = getattr(self.browser_watcher, "last_gql_rate_limited_time", 0.0)
                if isinstance(last_bw_rl, (int, float)) and last_bw_rl > 0:
                    bw_rem = int(max(0.0, 300.0 - (time.time() - float(last_bw_rl))))
                    if bw_rem > 0:
                        return bw_rem
            except Exception:
                pass
        return 0

    def _stop_watchers(self) -> None:
        """Stop both headless browser watcher and WebSocket PubSub presence client."""
        try:
            self.browser_watcher.stop()
        except Exception:
            pass
        try:
            self.pubsub_watcher.stop()
        except Exception:
            pass

    def _refresh_auth_if_needed(self) -> bool:
        """Reload Twitch OAuth token from token store or .env if updated via Web UI while daemon is running."""
        if not self._allow_token_reload and self.client.auth_token:
            return True
        try:
            env_tok = os.environ.get("TWITCH_AUTH_TOKEN", "").strip()
            env_path = os.path.join(BASE_DIR, ".env")
            if os.path.exists(env_path):
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        s = line.strip()
                        if s.startswith("TWITCH_AUTH_TOKEN="):
                            env_tok = s.split("=", 1)[1].strip().strip("'\"")
                            break
            from src.auth.twitch_auth import client_id_for, resolve_token
            latest_token = resolve_token(env_tok)
            if latest_token:
                latest_cid = client_id_for(latest_token)
                if latest_token != self.client.auth_token or latest_cid != self.client.client_id:
                    logger.info("[MINER] Detected updated Twitch token on disk; reloading session...")
                    self.client = TwitchClient(auth_token=latest_token, client_id=latest_cid)
                    self.client.validate_session()
                elif not self.client.user_id:
                    self.client.validate_session()
                return bool(self.client.user_id or self.client.auth_token)
        except Exception as e:
            logger.debug("Token reload check error: %s", e)
        return bool(self.client.auth_token)

    def _get_excluded_channels(self) -> Set[str]:
        """Return currently blacklisted/unproductive or rotated channel logins, pruning expired cooldowns."""
        now = time.time()
        expired_unprod = [
            ch for ch, ts in self.unproductive_channels.items()
            if (now - ts) >= self.unproductive_cooldown_secs
        ]
        for ch in expired_unprod:
            self.unproductive_channels.pop(ch, None)

        expired_rot = [
            ch for ch, ts in self.rotated_channels.items()
            if (now - ts) >= self.rotated_cooldown_secs
        ]
        for ch in expired_rot:
            self.rotated_channels.pop(ch, None)

        user_excluded = set()
        pref = ""
        try:
            cfg = load_mining_config()
            pref = str(cfg.get("preferred_channel") or "").lower().strip()
            for ch in (cfg.get("excluded_channels") or []):
                cl = str(ch).lower().strip()
                if cl and cl != pref:
                    user_excluded.add(cl)
        except Exception:
            pass

        excluded = set(self.unproductive_channels.keys()) | set(self.rotated_channels.keys()) | user_excluded
        if pref:
            excluded.discard(pref)
        return excluded

    def _mark_channel_rotated(self, channel_login: str):
        """Mark a channel as rotated after completing a 1-hour watch cycle so another channel is selected."""
        if channel_login and str(channel_login).strip():
            cl = str(channel_login).strip().lower()
            try:
                cfg = load_mining_config()
                pref = str(cfg.get("preferred_channel") or "").lower().strip()
                if pref and cl == pref:
                    return
            except Exception:
                pass
            self.rotated_channels[cl] = time.time()

    def _mark_channel_unproductive(self, channel_login: str, force: bool = False):
        """Temporarily blacklist a channel that failed to award drop progress."""
        if channel_login and str(channel_login).strip():
            cl = str(channel_login).strip().lower()
            if not force:
                try:
                    cfg = load_mining_config()
                    pref = str(cfg.get("preferred_channel") or "").lower().strip()
                    if pref and cl == pref:
                        return
                except Exception:
                    pass
            self.unproductive_channels[cl] = time.time()

    def _get_campaign_total_watched(
        self,
        game_name: str,
        camp_name: str,
        fallback_camp: Optional[dict] = None,
        live_drop_info: Optional[dict] = None,
        session_ctx: Optional[dict] = None,
    ) -> int:
        """
        Compute total watched minutes across drops in the active campaign so any 1-minute progress increase
        is accurately detected during the 2-5 minute watchdog check.
        """
        inv = self.last_inventory or {}
        inv_camps = inv.get("dropCampaignsInProgress") or inv.get("dropCampaignInProgress") or []
        if isinstance(inv_camps, dict):
            inv_camps = [inv_camps]

        total_watched = 0
        matched = False
        for ic in inv_camps:
            if str(ic.get("status") or "").upper() == "EXPIRED" or is_campaign_expired(ic):
                continue
            igame = extract_game_name(ic, "").lower()
            icname = str(ic.get("name") or "").lower()
            gl = game_name.lower()
            cid_match = bool(fallback_camp and fallback_camp.get("id") and ic.get("id") == fallback_camp.get("id"))
            if (
                cid_match
                or igame == gl
                or (gl and igame and (gl in igame or igame in gl))
                or (camp_name and icname == camp_name.lower())
            ):
                matched = True
                for d in ic.get("timeBasedDrops") or []:
                    s = d.get("self") or {}
                    total_watched += int(s.get("currentMinutesWatched") or 0)

        if not matched and fallback_camp:
            for d in fallback_camp.get("timeBasedDrops") or []:
                s = d.get("self") or {}
                total_watched += int(s.get("currentMinutesWatched") or 0)

        if live_drop_info:
            total_watched = max(total_watched, int(live_drop_info.get("current_drop_watched") or 0))
        if isinstance(session_ctx, dict):
            sess_game = str((session_ctx.get("game") or {}).get("displayName") or (session_ctx.get("game") or {}).get("name") or "").lower()
            if not sess_game or sess_game == game_name.lower() or game_name.lower() in sess_game:
                total_watched = max(total_watched, int(session_ctx.get("currentMinutesWatched") or 0))
        return total_watched

    def _get_global_watched_total(self, session_ctx: Optional[dict] = None) -> int:
        """
        Game-agnostic progress signal: total watched minutes across ALL in-progress drop campaigns in the
        inventory (+ claimed-drop count), incorporating live DropCurrentSessionContext per matching drop
        without double-counting it against inventory minutes.
        """
        inv = self.last_inventory or {}
        inv_camps = inv.get("dropCampaignsInProgress") or inv.get("dropCampaignInProgress") or []
        if isinstance(inv_camps, dict):
            inv_camps = [inv_camps]

        sess_drop_id = ""
        sess_watched = 0
        if isinstance(session_ctx, dict):
            sess_drop_id = str(session_ctx.get("dropID") or "").lower()
            sess_watched = int(session_ctx.get("currentMinutesWatched") or 0)

        total = 0
        for ic in inv_camps:
            if not isinstance(ic, dict):
                continue
            for d in ic.get("timeBasedDrops") or []:
                s = d.get("self") or {}
                watched = int(s.get("currentMinutesWatched") or 0)
                if sess_drop_id and str(d.get("id") or "").lower() == sess_drop_id:
                    watched = max(watched, sess_watched)
                total += watched
                if s.get("isClaimed"):
                    total += 1000000
        total += len(inv.get("gameEventDrops") or []) * 1000000
        return total

    def _get_config_signature(self) -> tuple:
        """Return a comparable signature of the current mining config to detect user changes immediately."""
        cfg = load_mining_config()
        mode = cfg.get("mode", "default")
        queue = tuple(g.lower().strip() for g in cfg.get("queue", []) if g.strip())
        updated_at = cfg.get("updated_at", 0)
        return (mode, queue, updated_at)

    def _has_config_changed(self, initial_sig: tuple) -> bool:
        """Check if the user changed the selected game/queue or mining mode."""
        return self._get_config_signature() != initial_sig

    def process_external_claim_request(self) -> int:
        """
        Atomically read and remove data/claim_request.json written by the dashboard,
        execute the drop claim (via active Chromium when available), and persist updated cache.
        """
        req_file = self._get_claim_request_file()
        if not os.path.exists(req_file):
            return 0

        processing_file = f"{req_file}.processing.{os.getpid()}"
        target_read_file = processing_file
        try:
            os.replace(req_file, processing_file)
        except FileNotFoundError:
            return 0
        except Exception:
            target_read_file = req_file

        payload: Dict[str, Any] = {}
        try:
            with open(target_read_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    payload = loaded
        except FileNotFoundError:
            return 0
        except Exception as err:
            logger.debug("Invalid external claim request JSON: %s", err)
            payload = {}
        finally:
            try:
                if os.path.exists(target_read_file):
                    os.remove(target_read_file)
            except OSError:
                pass
            if target_read_file != processing_file:
                try:
                    if os.path.exists(processing_file):
                        os.remove(processing_file)
                except OSError:
                    pass

        drop_id = str(payload.get("drop_instance_id") or "").strip()
        claimed = 0
        bw = self._bw_or_none()
        if drop_id:
            try:
                if self.client.claim_drop(drop_id, browser_watcher=bw):
                    claimed = 1
                    if self.last_inventory:
                        camps = (
                            self.last_inventory.get("dropCampaignsInProgress")
                            or self.last_inventory.get("dropCampaignInProgress")
                            or []
                        )
                        if isinstance(camps, dict):
                            camps = [camps]
                        for camp in camps:
                            c_game = extract_game_name(camp, "Unknown")
                            for d in (camp.get("timeBasedDrops") or []):
                                s_data = d.get("self") or {}
                                inst_id = str(s_data.get("dropInstanceID") or s_data.get("dropInstanceId") or "")
                                d_id = str(d.get("id") or "")
                                if drop_id in (inst_id, d_id) or (inst_id and drop_id in inst_id):
                                    s_data["isClaimed"] = True
                                    self._record_claimed_drop_to_inventory(
                                        d.get("name", "Drop Reward"),
                                        c_game,
                                        d.get("image_url", ""),
                                    )
            except Exception as err:
                logger.warning("[MINER] External claim request failed for %s: %s", drop_id, err)
        else:
            claimed = self.claim_pending_drops(force=True)

        self._persist_inventory_cache()
        if claimed > 0:
            logger.info("[MINER] Processed external claim request: claimed %d drop(s).", claimed)
        return claimed

    def _interruptible_sleep(self, total_seconds: float, initial_sig: tuple) -> bool:
        """
        Sleep up to total_seconds in 0.2-second slices, waking up immediately if
        mining selection/queue/mode changed or daemon stopped.
        Checks data/claim_request.json roughly every 1s when present.
        Returns True if interrupted by a config change or stop signal.
        """
        end_time = time.time() + total_seconds
        req_file = self._get_claim_request_file()
        last_claim_check = 0.0
        while time.time() < end_time:
            if not self.running or self._has_config_changed(initial_sig):
                return True
            now = time.time()
            if (now - last_claim_check) >= 1.0:
                last_claim_check = now
                if os.path.exists(req_file):
                    try:
                        self.process_external_claim_request()
                    except Exception as err:
                        logger.debug("External claim request check error: %s", err)
            remaining = end_time - time.time()
            if remaining > 0:
                time.sleep(min(0.2, remaining))
        return not self.running or self._has_config_changed(initial_sig)

    def notify(self, message: str):
        """Send notification to user-configured webhook (Discord/Telegram compatible)."""
        logger.info("[NOTIFICATION] %s", message)
        if not self.webhook_url:
            return
        try:
            payload = {"content": f"[Twitch Drops Miner]: {message}"}
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                self.webhook_url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "AutoLootClaimer/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8):
                pass
        except Exception as e:
            logger.warning("Failed to send webhook notification: %s", e)

    def _should_poll_inventory(
        self,
        live_drop_info: Optional[dict] = None,
        force: bool = False,
        session_ctx: Optional[dict] = None,
    ) -> bool:
        """
        Determine if a full GQL Inventory fetch is warranted.
        Inventory is only polled:
        1. On startup or when no inventory data is cached yet,
        2. On scheduled 10-15m intervals with gentle random jitter,
        3. When a drop completed or reached 100% (via live_drop_info or session_ctx),
        4. When explicitly forced (e.g. drop completion, queue swap, or user action).
        """
        if force or not self.last_inventory:
            return True

        now = time.time()
        # Schedule next interval check with gentle jitter (10-15 mins = 600-900 seconds)
        jitter = random.uniform(-60.0, 60.0)
        interval = max(600.0, self.inventory_interval_secs + jitter)
        if (now - self.last_inventory_time) >= interval:
            return True

        # Check if live drop progress indicates completion
        if live_drop_info:
            req = int(live_drop_info.get("current_drop_required") or 0)
            watched = int(live_drop_info.get("current_drop_watched") or 0)
            if req > 0 and watched >= req:
                return True

        # Check if real-time session context indicates drop completion
        if isinstance(session_ctx, dict):
            s_req = int(session_ctx.get("requiredMinutesWatched") or 0)
            s_watched = int(session_ctx.get("currentMinutesWatched") or 0)
            if s_req > 0 and s_watched >= s_req:
                return True

        # Check cached inventory for any completed unclaimed drops
        inv = self.last_inventory or {}
        campaigns = inv.get("dropCampaignsInProgress") or inv.get("dropCampaignInProgress") or []
        if isinstance(campaigns, dict):
            campaigns = [campaigns]
        for camp in campaigns:
            for drop in camp.get("timeBasedDrops", []):
                self_data = drop.get("self") or {}
                if not self_data.get("isClaimed"):
                    w = int(self_data.get("currentMinutesWatched") or 0)
                    r = int(drop.get("requiredMinutesWatched") or 0)
                    if r > 0 and w >= r:
                        return True

        return False

    def claim_pending_drops(
        self,
        force: bool = False,
        live_drop_info: Optional[dict] = None,
        session_ctx: Optional[dict] = None,
    ) -> int:
        """Scan inventory for any drops that reached 100% but were not yet claimed."""
        if force:
            self.failed_claim_ids.clear()
            self.failed_claim_counts.clear()
            self.claim_backoff.clear()
        bw = self._bw_or_none()
        if not force and self._is_rate_limited(browser_active=bool(bw)):
            return 0
        claimed_count = 0
        try:
            now = time.time()
            if self._should_poll_inventory(live_drop_info=live_drop_info, session_ctx=session_ctx, force=force):
                inv = self._fetch_inventory()
                if inv:
                    self.last_inventory = inv
                    self.last_inventory_time = now
                    self._persist_inventory_cache(session_ctx=session_ctx)
            else:
                inv = self.last_inventory or {}
            campaigns = inv.get("dropCampaignsInProgress") or inv.get("dropCampaignInProgress") or []
            if isinstance(campaigns, dict):
                campaigns = [campaigns]

            for camp in campaigns:
                game_name = extract_game_name(camp, "Unknown")
                camp_status = str(camp.get("status") or "").upper()
                camp_end = str(camp.get("endAt") or "")
                # Skip campaigns whose claim window (>24h past endAt) has already expired
                if camp_status == "EXPIRED" and camp_end and is_timestamp_expired(camp_end, grace_seconds=86400):
                    continue

                for drop in camp.get("timeBasedDrops", []):
                    self_data = drop.get("self") or {}
                    is_claimed = bool(self_data.get("isClaimed", False))
                    drop_id = self_data.get("dropInstanceID") or self_data.get("dropInstanceId") or drop.get("id")
                    watched = int(self_data.get("currentMinutesWatched") or 0)
                    required = int(drop.get("requiredMinutesWatched") or 0)
                    drop_end = str(drop.get("endAt") or camp_end)

                    if not drop_id or is_claimed or drop_id in self.failed_claim_ids:
                        continue
                    if drop_end and is_timestamp_expired(drop_end, grace_seconds=86400):
                        self.failed_claim_ids.add(drop_id)
                        continue

                    # Respect exponential backoff on previously failed claim attempts
                    if drop_id in self.claim_backoff and now < self.claim_backoff[drop_id]:
                        continue

                    if watched >= required and required > 0:
                        # If dropInstanceID is missing from cached data, refresh inventory to fetch the authentic instance UUID
                        if not self_data.get("dropInstanceID") and not self_data.get("dropInstanceId"):
                            fresh_inv = self._fetch_inventory()
                            if fresh_inv:
                                self.last_inventory = fresh_inv
                                self.last_inventory_time = time.time()
                                self._persist_inventory_cache(session_ctx=session_ctx)
                                for fc in (fresh_inv.get("dropCampaignsInProgress") or []):
                                    for fd in fc.get("timeBasedDrops", []):
                                        if fd.get("id") == drop.get("id"):
                                            fs = fd.get("self") or {}
                                            drop_id = fs.get("dropInstanceID") or fs.get("dropInstanceId") or drop_id
                                            self_data = fs
                                            is_claimed = bool(fs.get("isClaimed", False))
                                            break
                            if is_claimed:
                                continue

                        drop_name = drop.get("name", "Drop Reward")
                        logger.info("Found claimable drop: %s (%s) [%d/%d min]", drop_name, game_name, watched, required)
                        if self.client.claim_drop(drop_id, browser_watcher=self._bw_or_none()):
                            claimed_count += 1
                            self_data["isClaimed"] = True
                            self.failed_claim_counts.pop(drop_id, None)
                            self.claim_backoff.pop(drop_id, None)
                            self._record_claimed_drop_to_inventory(
                                drop_name,
                                game_name,
                                drop.get("image_url", ""),
                            )
                            self._persist_inventory_cache(session_ctx=session_ctx)
                            self.notify(f"Successfully claimed **{drop_name}** for **{game_name}**!")
                        else:
                            fail_count = self.failed_claim_counts.get(drop_id, 0) + 1
                            self.failed_claim_counts[drop_id] = fail_count
                            # Exponential backoff: ~60s * 2^(fail_count-1) with gentle random jitter
                            backoff_secs = min(900.0, 60.0 * (2 ** (fail_count - 1)) + random.uniform(5.0, 15.0))
                            self.claim_backoff[drop_id] = now + backoff_secs
                            if fail_count >= 5:
                                # Rather than permanently blacklisting forever, set a 30m cooldown so transient issues or account linking can recover
                                logger.warning(
                                    "Drop %s (%s) could not be claimed after %d attempts. Backing off for 30 minutes (check if game account is linked).",
                                    drop_name, game_name, fail_count
                                )
                                self.claim_backoff[drop_id] = now + 1800.0
                            else:
                                logger.info(
                                    "Drop %s (%s) claim attempt %d/5 failed; backing off for %.1fs.",
                                    drop_name, game_name, fail_count, backoff_secs
                                )
        except Exception as err:
            logger.error("Error checking pending drops: %s", err)
        return claimed_count

    def _get_live_drop_progress(
        self,
        game_name: str,
        camp_name: str,
        fallback_camp: Optional[dict] = None,
        session_ctx: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """
        Extract the active unclaimed drop's current watch progress for telemetry.
        Cross-references gameEventDrops, Inventory, and DropCurrentSessionContext to accurately
        track live per-minute progress and detect when all drops in a campaign are completed.
        """
        inv = self.last_inventory or {}
        inv_camps = inv.get("dropCampaignsInProgress") or inv.get("dropCampaignInProgress") or []
        if isinstance(inv_camps, dict):
            inv_camps = [inv_camps]

        # Build claimed set from gameEventDrops
        claimed_ids = set()
        for ce in (inv.get("gameEventDrops") or []):
            if isinstance(ce, dict) and ce.get("id"):
                cid = str(ce.get("id")).lower()
                claimed_ids.add(cid)
                if "_custom_id_" in cid:
                    for part in cid.split("_custom_id_"):
                        claimed_ids.add(part)

        target_camps = []
        for ic in inv_camps:
            if str(ic.get("status") or "").upper() == "EXPIRED" or is_campaign_expired(ic):
                continue
            igame = extract_game_name(ic, "").lower()
            icname = str(ic.get("name") or "").lower()
            if igame == game_name.lower() or (camp_name and icname == camp_name.lower()):
                target_camps.append(ic)

        if not target_camps and fallback_camp:
            target_camps = [fallback_camp]

        sess_drop_id = ""
        sess_watched = 0
        sess_req = 0
        sess_game = ""
        if isinstance(session_ctx, dict):
            sess_drop_id = str(session_ctx.get("dropID") or "").lower()
            sess_watched = int(session_ctx.get("currentMinutesWatched") or 0)
            sess_req = int(session_ctx.get("requiredMinutesWatched") or 0)
            sess_game = str(
                (session_ctx.get("game") or {}).get("displayName")
                or (session_ctx.get("game") or {}).get("name")
                or ""
            ).lower()

        best_drop = None
        for tc in target_camps:
            sorted_drops = sorted(
                tc.get("timeBasedDrops") or [],
                key=lambda x: (int(x.get("requiredMinutesWatched") or 0), str(x.get("name") or "")),
            )
            for d in sorted_drops:
                s = d.get("self") or {}
                d_id = str(d.get("id") or "").lower()
                drop_inst_id = str(s.get("dropInstanceID") or s.get("dropInstanceId") or "")
                req = int(d.get("requiredMinutesWatched") or 0)
                subs = int(d.get("requiredSubs") or 0)
                if req <= 0 or subs > 0:
                    continue
                watched = int(s.get("currentMinutesWatched") or 0)
                if sess_drop_id and d_id == sess_drop_id:
                    watched = max(watched, sess_watched)
                elif (
                    (not sess_game or sess_game == game_name.lower() or game_name.lower() in sess_game)
                    and sess_req > 0
                    and req == sess_req
                    and sess_watched > watched
                ):
                    watched = max(watched, sess_watched)

                is_claimed = bool(s.get("isClaimed")) or (d_id and d_id in claimed_ids)
                if is_claimed or (drop_inst_id and drop_inst_id in self.failed_claim_ids):
                    continue
                # If watched >= req and we already ran claim_pending_drops(), treat as completed so miner swaps immediately
                if watched >= req:
                    continue

                pct = min(100, int((watched / req) * 100)) if req > 0 else 0
                candidate = {
                    "current_drop_name": d.get("name") or "Drop Reward",
                    "current_drop_watched": watched,
                    "current_drop_required": req,
                    "current_drop_percent": pct,
                    "current_drop_remaining": max(0, req - watched),
                }
                if best_drop is None or (watched > 0 and best_drop["current_drop_watched"] == 0):
                    best_drop = candidate
                    if watched > 0 and watched < req:
                        return best_drop

        if (
            best_drop
            and best_drop["current_drop_watched"] == 0
            and sess_watched > 0
            and (not sess_game or sess_game == game_name.lower() or game_name.lower() in sess_game)
            and sess_watched < best_drop["current_drop_required"]
        ):
            req = best_drop["current_drop_required"]
            best_drop["current_drop_watched"] = sess_watched
            best_drop["current_drop_percent"] = min(100, int((sess_watched / req) * 100)) if req > 0 else 0
            best_drop["current_drop_remaining"] = max(0, req - sess_watched)

        return best_drop or {}

    def _campaign_has_unclaimed_watchable_drops(self, camp: dict) -> bool:
        """Check if a campaign still has any watch-time drops that need watching."""
        if is_campaign_expired(camp):
            return False
        inv = self.last_inventory or {}
        claimed_ids = set()
        for ce in (inv.get("gameEventDrops") or []):
            if isinstance(ce, dict) and ce.get("id"):
                cid = str(ce.get("id")).lower()
                claimed_ids.add(cid)
                if "_custom_id_" in cid:
                    for part in cid.split("_custom_id_"):
                        claimed_ids.add(part)

        for d in camp.get("timeBasedDrops", []):
            req = int(d.get("requiredMinutesWatched") or 0)
            subs = int(d.get("requiredSubs") or 0)
            if req <= 0 or subs > 0:
                continue
            s = d.get("self") or {}
            d_id = str(d.get("id") or "").lower()
            drop_inst_id = str(s.get("dropInstanceID") or s.get("dropInstanceId") or "")
            if s.get("isClaimed", False) or (d_id and d_id in claimed_ids):
                continue
            if drop_inst_id and drop_inst_id in self.failed_claim_ids:
                continue
            watched = int(s.get("currentMinutesWatched") or 0)
            if watched < req:
                return True
        return False

    def get_eligible_campaigns(self) -> List[dict]:
        """
        Return ordered list of eligible campaigns based on the user's mining queue and mode.
        Automatically pops completed games from the front of the queue so mining swaps immediately!
        """
        config = load_mining_config()
        mode = config.get("mode", "default")
        if mode == "stopped":
            logger.info("[STOPPED MODE] Miner is stopped by user. No streams will be watched.")
            return []
        queue_games = [g.strip() for g in config.get("queue", []) if g.strip()]
        if not queue_games and self.priority_games and mode != "selective":
            queue_games = list(self.priority_games)

        now = time.time()
        force_refresh = (now - self.last_campaign_refresh >= 3600)
        campaigns = self.client.get_all_active_campaigns(
            priority_games=[g.lower() for g in queue_games],
            force_refresh=force_refresh,
            include_expired_inventory=False,
            inv_override=self.last_inventory if self.last_inventory else None,
        )
        if force_refresh:
            self.last_campaign_refresh = now
            logger.info("[MINER] Refreshed active drop campaigns roster (Found %d campaigns)", len(campaigns))

        if not campaigns:
            logger.info("No active drop campaigns found on Twitch right now.")
            return []

        eligible = [c for c in campaigns if self._campaign_has_unclaimed_watchable_drops(c)]

        # Auto-prune any queued games that have completed all watch-time drops (or have no active watchable campaigns)
        if queue_games and campaigns:
            for qg in list(queue_games):
                qg_low = qg.lower()
                matching_eligible = [
                    c for c in eligible
                    if qg_low == extract_game_name(c, "").lower()
                    or qg_low in extract_game_name(c, "").lower()
                    or qg_low in (c.get("name") or "").lower()
                ]
                if not matching_eligible:
                    # Check if this game exists in campaigns at all (meaning it finished)
                    was_in_all = any(
                        qg_low == extract_game_name(c, "").lower()
                        or qg_low in extract_game_name(c, "").lower()
                        or qg_low in (c.get("name") or "").lower()
                        for c in campaigns
                    )
                    if was_in_all:
                        logger.info("[QUEUE] '%s' has completed all watchable drops! Removing from queue and advancing to next game.", qg)
                        remove_from_mining_queue(qg)
                        queue_games = [g for g in queue_games if g.lower() != qg_low]

        if not eligible:
            logger.info("All watch-time drops in currently active campaigns have already been claimed! You are all caught up.")
            return []

        # Prune expired campaign stall cooldowns
        expired_stalls = [
            g for g, ts in self.stalled_campaigns.items()
            if (now - ts) >= self.stalled_campaign_cooldown_secs
        ]
        for g in expired_stalls:
            self.stalled_campaigns.pop(g, None)

        queue_low_set = {g.lower() for g in queue_games}

        def _deprioritize_stalled(camps: List[dict]) -> List[dict]:
            if len(camps) <= 1:
                return camps
            active_camps = []
            stalled_or_badge_camps = []
            for camp in camps:
                gname = extract_game_name(camp, "").lower()
                is_stalled = gname in self.stalled_campaigns
                is_unrequested_badge = (
                    mode == "default"
                    and gname in ("evolutions", "twitch global drop")
                    and not any(qg == gname or qg in gname for qg in queue_low_set)
                )
                if is_stalled or is_unrequested_badge:
                    stalled_or_badge_camps.append(camp)
                else:
                    active_camps.append(camp)
            return active_camps + stalled_or_badge_camps

        # Order eligible campaigns strictly by queue order first
        if mode == "selective":
            if not queue_games:
                logger.info("[SELECTIVE MODE] Queue is empty. Add games to the queue to start mining.")
                return []

            ordered_selective = []
            seen_ids = set()
            for qg in queue_games:
                qg_low = qg.lower()
                for camp in eligible:
                    cid = camp.get("id") or id(camp)
                    if cid in seen_ids:
                        continue
                    gname = extract_game_name(camp, "").lower()
                    cname = (camp.get("name") or "").lower()
                    if qg_low == gname or qg_low in gname or qg_low in cname:
                        ordered_selective.append(camp)
                        seen_ids.add(cid)

            if not ordered_selective:
                logger.info("[SELECTIVE MODE] No active watch-time drops match your queued games (%s) right now.", ", ".join(queue_games))
                return []
            return _deprioritize_stalled(ordered_selective)

        # 'default' mode: Mine queued games in exact queue order first, then auto-mine remaining eligible campaigns
        if queue_games:
            prioritized = []
            others = []
            seen_ids = set()
            for qg in queue_games:
                qg_low = qg.lower()
                for camp in eligible:
                    cid = camp.get("id") or id(camp)
                    if cid in seen_ids:
                        continue
                    gname = extract_game_name(camp, "").lower()
                    cname = (camp.get("name") or "").lower()
                    if qg_low == gname or qg_low in gname or qg_low in cname:
                        prioritized.append(camp)
                        seen_ids.add(cid)
            for camp in eligible:
                cid = camp.get("id") or id(camp)
                if cid not in seen_ids:
                    others.append(camp)
                    seen_ids.add(cid)
            return _deprioritize_stalled(prioritized + others)

        return _deprioritize_stalled(eligible)

    def select_active_campaign(self) -> Optional[dict]:
        """Select the highest priority single campaign that still has unclaimed watch-time drops."""
        eligible = self.get_eligible_campaigns()
        return eligible[0] if eligible else None

    def _handle_mid_cycle_swap(self, old_channel_name: str, old_game_name: str):
        """Log swap and only set switching=True if server.py hasn't already resolved the new active stream."""
        self._stop_watchers()
        new_cfg = load_mining_config()
        next_target = new_cfg.get("selected_game") or "Auto-Queue"
        log_event(
            "MINER_LOOP",
            "mid_cycle_swap",
            {
                "old_channel": old_channel_name,
                "old_game": old_game_name,
                "next_target": next_target,
                "mode": new_cfg.get("mode"),
                "queue_size": len(new_cfg.get("queue", [])),
            },
        )
        logger.info(
            "[MINER] Active mine swapped (mode=%s, next=%s, queue=%d)! Instantly leaving %s (%s) and switching to new stream.",
            new_cfg.get("mode"), next_target, len(new_cfg.get("queue", [])), old_channel_name, old_game_name
        )
        self.current_stream = None
        try:
            if os.path.exists(STATUS_FILE):
                with open(STATUS_FILE, "r", encoding="utf-8") as f:
                    curr_stat = json.load(f) or {}
                if curr_stat.get("active") and (time.time() - float(curr_stat.get("switched_at") or 0)) < 30:
                    return
        except Exception:
            pass

        save_miner_status({
            "active": False,
            "switching": True,
            "game": new_cfg.get("selected_game") or "",
            "selected_game": new_cfg.get("selected_game") or "",
            "channel_name": "",
            "channel_login": "",
            "channel_id": "",
            "stream_id": "",
            "stream_url": "",
            "viewers": 0,
            "queue": new_cfg.get("queue", []),
            "mode": new_cfg.get("mode", "default"),
            "message": f"Left {old_channel_name} ({old_game_name}). Switching to next target: {next_target}...",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })

    def run_cycle(self):
        """Single iteration of the mining loop - watches ONLY 1 stream at a time and swaps on completion or queue change."""
        cycle_sig = self._get_config_signature()
        config_just_swapped = (self.last_config_sig is not None and self.last_config_sig != cycle_sig)
        self.last_config_sig = cycle_sig

        config = load_mining_config()
        queue_cfg = config.get("queue", [])
        selected_game_cfg = queue_cfg[0] if queue_cfg else ""
        mode_cfg = config.get("mode", "default")

        if not self._refresh_auth_if_needed():
            save_miner_status({
                "active": False,
                "paused": False,
                "selected_game": selected_game_cfg,
                "queue": queue_cfg,
                "mode": mode_cfg,
                "message": "Waiting for valid Twitch login token (connect your Twitch account in the Accounts tab)...",
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            self._interruptible_sleep(15, cycle_sig)
            return

        pause_when_user_active = os.environ.get("TWITCH_PAUSE_WHEN_USER_ACTIVE", "").strip().lower() == "true"

        # 1. Always refresh inventory & claim pending drops (unless user just clicked switch in last second)
        if not config_just_swapped:
            self.claim_pending_drops()
            if self._has_config_changed(cycle_sig):
                logger.info("[MINER] Queue/selection changed during claim check. Switching immediately.")
                return

            if pause_when_user_active and self.client.is_user_actively_using_twitch():
                self._stop_watchers()
                log_event("MINER_LOOP", "paused_user_active", {"mode": mode_cfg, "selected_game": selected_game_cfg})
                logger.info("[MINER] User is currently using Twitch. Pausing miner to ensure ONLY 1 viewing of Twitch.")
                save_miner_status({
                    "active": False,
                    "paused": True,
                    "user_active": True,
                    "presence_conflict": True,
                    "browser_active": False,
                    "browser_watcher": self.browser_watcher.last_state,
                    "conflict_warning": "Miner paused: You are currently using Twitch. Mining will resume automatically when you finish.",
                    "selected_game": selected_game_cfg,
                    "queue": queue_cfg,
                    "mode": mode_cfg,
                    "message": "Miner paused: You started using Twitch. Mining will resume automatically when you finish.",
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                })
                self._interruptible_sleep(60, cycle_sig)
                return

        # 2. Pick eligible campaign(s) in queue order and find 1 live stream
        eligible_campaigns = self.get_eligible_campaigns()
        # Re-read config in case get_eligible_campaigns auto-pruned a completed game from the queue
        config = load_mining_config()
        queue_cfg = config.get("queue", [])
        selected_game_cfg = queue_cfg[0] if queue_cfg else ""
        cycle_sig = self._get_config_signature()
        self.last_config_sig = cycle_sig

        if not eligible_campaigns:
            self._stop_watchers()
            if mode_cfg == "stopped":
                msg = "Miner is stopped. Twitch stream viewing is completely turned off."
            elif mode_cfg == "selective" and queue_cfg:
                msg = f"Queued games ({', '.join(queue_cfg)}) have no active watch-time drops right now."
            elif mode_cfg == "selective":
                msg = "Selective mode active: Add games to your mining queue below to start mining."
            else:
                msg = "No eligible campaigns to mine at this moment."

            log_event("MINER_LOOP", "no_eligible_campaigns", {"mode": mode_cfg, "queue": queue_cfg, "message": msg})
            save_miner_status({
                "active": False,
                "switching": False,
                "paused": False,
                "browser_active": False,
                "browser_watcher": self.browser_watcher.last_state,
                "channel_name": "",
                "channel_login": "",
                "channel_id": "",
                "stream_id": "",
                "stream_url": "",
                "viewers": 0,
                "selected_game": selected_game_cfg,
                "queue": queue_cfg,
                "mode": mode_cfg,
                "message": msg,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            logger.info("[MINER] %s Waiting (will wake immediately if queue changes)...", msg)
            self._interruptible_sleep(600 if mode_cfg != "stopped" else 60, cycle_sig)
            return

        chosen_campaign = None
        channel = None
        game_name = "Unknown"
        camp_name = "Unknown"

        # Check if web server already pre-resolved the live channel for this swap
        pre_switched_stat = {}
        if os.path.exists(STATUS_FILE):
            try:
                with open(STATUS_FILE, "r", encoding="utf-8") as f:
                    pre_switched_stat = json.load(f) or {}
            except Exception:
                pre_switched_stat = {}

        excluded_channels = self._get_excluded_channels()

        # Try eligible campaigns in exact priority/queue order (if #1 in queue has no live stream online, falls back to #2 in queue!)
        for candidate_camp in eligible_campaigns:
            if self._has_config_changed(cycle_sig):
                logger.info("[MINER] Queue changed while searching for stream. Switching immediately...")
                return
            cand_game = extract_game_name(candidate_camp, "Unknown")
            cand_name = candidate_camp.get("name", cand_game)

            # Adopt pre-resolved stream from server.py if fresh (<60s), matches cand_game, and is not blacklisted
            pre_login = str(pre_switched_stat.get("channel_login") or "").lower().strip()
            if (
                pre_switched_stat.get("active")
                and pre_login
                and pre_login not in excluded_channels
                and str(pre_switched_stat.get("game") or "").lower() == cand_game.lower()
                and (time.time() - float(pre_switched_stat.get("switched_at") or 0)) < 60
            ):
                chosen_campaign = candidate_camp
                channel = {
                    "channel_id": str(pre_switched_stat.get("channel_id") or ""),
                    "channel_login": pre_switched_stat["channel_login"],
                    "channel_name": pre_switched_stat.get("channel_name") or pre_switched_stat["channel_login"],
                    "stream_id": str(pre_switched_stat.get("stream_id") or ""),
                    "stream_title": str(pre_switched_stat.get("stream_title") or ""),
                    "viewers": int(pre_switched_stat.get("viewers") or 0),
                    "game_name": cand_game,
                    "game_id": str(pre_switched_stat.get("game_id") or ""),
                    "verified_drops": bool(pre_switched_stat.get("verified_drops", True)),
                    "has_drops_in_title": bool(pre_switched_stat.get("has_drops_in_title", True)),
                }
                game_name = cand_game
                camp_name = cand_name
                logger.info("[MINER] Adopted instant-switched stream %s (@%s) for '%s'", channel["channel_name"], channel["channel_login"], game_name)
                break

            logger.info("[MINER] Checking live streams with drops enabled for '%s' (%s)...", cand_game, cand_name)
            found_ch = None
            pref_ch = str(config.get("preferred_channel") or "").lower().strip()
            if pref_ch:
                found_ch = self.client.resolve_specific_channel(pref_ch, cand_game)
                if found_ch:
                    logger.info("[MINER] Found user preferred channel %s (@%s) for '%s'", found_ch["channel_name"], found_ch["channel_login"], cand_game)
            if not found_ch:
                found_ch = self.client.find_eligible_channel(
                    cand_game,
                    fast_first=True,
                    excluded_channels=excluded_channels,
                )
            if not found_ch and self.rotated_channels:
                # If all live channels were excluded due to 1-hour rotation, retry excluding only unproductive channels
                unprod_only = set(self.unproductive_channels.keys())
                found_ch = self.client.find_eligible_channel(
                    cand_game,
                    fast_first=True,
                    excluded_channels=unprod_only,
                )
            if not found_ch and excluded_channels:
                # If all live channels for this game were on cooldown, retry without exclusions rather than sitting idle
                found_ch = self.client.find_eligible_channel(
                    cand_game,
                    fast_first=True,
                    excluded_channels=None,
                )
                if found_ch and found_ch.get("channel_login"):
                    self.unproductive_channels.pop(str(found_ch["channel_login"]).strip().lower(), None)
                    self.rotated_channels.pop(str(found_ch["channel_login"]).strip().lower(), None)
            if found_ch:
                chosen_campaign = candidate_camp
                channel = found_ch
                game_name = cand_game
                camp_name = cand_name
                break

        if not chosen_campaign or not channel:
            self._stop_watchers()
            first_camp = eligible_campaigns[0]
            game_name = extract_game_name(first_camp, "Unknown")
            camp_name = first_camp.get("name", game_name)
            log_event("MINER_LOOP", "no_live_streams", {"game": game_name, "campaign": camp_name})
            logger.warning("[MINER] No live streams with drops enabled for '%s'. Retrying in 5 minutes (or immediately on queue change)...", game_name)
            save_miner_status({
                "active": False,
                "browser_active": False,
                "browser_watcher": self.browser_watcher.last_state,
                "game": game_name,
                "campaign": camp_name,
                "selected_game": selected_game_cfg or game_name,
                "queue": queue_cfg,
                "mode": mode_cfg,
                "message": f"No live streams currently online with drops enabled for {game_name}. Retrying in 5 minutes...",
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            self._interruptible_sleep(300, cycle_sig)
            return

        stream_url = f"https://www.twitch.tv/{channel['channel_login']}"
        log_event(
            "MINER_LOOP",
            "select_stream",
            {
                "channel": channel["channel_login"],
                "channel_id": channel.get("channel_id", ""),
                "game": game_name,
                "campaign": camp_name,
                "viewers": channel["viewers"],
            },
        )
        logger.info(
            "[MINER] Watching 1 stream: %s (@%s) for '%s' with %d viewers | Queue size: %d | URL: %s",
            channel["channel_name"], channel["channel_login"], game_name, channel["viewers"],
            len(queue_cfg), stream_url
        )

        # Open real headless Chromium page FIRST when available so Twitch's web player natively maintains drops telemetry
        if self.browser_watcher.is_available():
            bw_state = self.browser_watcher.watch_channel(
                channel["channel_login"],
                auth_token=self.client.auth_token,
                device_id=self.client.device_id,
                user_login=self.client.user_login,
                user_id=self.client.user_id,
                session_id=getattr(self.client, "session_id", ""),
            )
            logger.info("[MINER] Browser watcher state for @%s: %s", channel["channel_login"], (bw_state or {}).get("status"))
        browser_active = self._bw_or_none(channel["channel_login"]) is not None

        # Only rotate Python client session identity & run PubSub when Chromium is NOT active
        if not browser_active:
            self.client.new_session_id()
            try:
                self.pubsub_watcher.start(
                    channel["channel_id"],
                    channel_login=channel["channel_login"],
                    auth_token=self.client.auth_token,
                )
            except Exception as err:
                logger.debug("[MINER] PubSub watcher start error: %s", err)
        else:
            try:
                self.pubsub_watcher.stop()
            except Exception:
                pass

        presence_info: Dict[str, Any] = {}
        user_active = False
        presence_conflict = False
        conflict_msg = ""
        if pause_when_user_active:
            presence_info = self.client.get_user_presence_info()
            user_active = bool(presence_info.get("is_active"))
            presence_conflict = bool(user_active and not browser_active)
            if presence_conflict:
                avail = presence_info.get("availability") or "ONLINE"
                act = presence_info.get("activity_type") or "Active"
                conflict_msg = (
                    f"Twitch detected active viewing on another device/browser ({avail}). "
                    "Twitch only credits drops to 1 stream at a time across your account. "
                    "If drop progress stalls, close other Twitch tabs or mobile apps."
                )
                logger.warning(
                    "[MINER] Notice: Twitch detected active user presence/viewing on another session (availability=%s, activity=%s). "
                    "Twitch only credits watch time to 1 stream at a time across your account. "
                    "Close other Twitch tabs or mobile apps to avoid drop progress stalls.",
                    avail, act
                )

        # Immediately write active stream status BEFORE fetching playback info or sending heartbeat so UI updates with 0 lag
        initial_drop_info = self._get_live_drop_progress(game_name, camp_name, fallback_camp=chosen_campaign)
        baseline_watched = self._get_campaign_total_watched(
            game_name, camp_name, fallback_camp=chosen_campaign, live_drop_info=initial_drop_info
        )
        last_progress_minute = 0
        progress_verified = False
        baseline_global = self._get_global_watched_total()
        init_rl = self._is_rate_limited(browser_active=browser_active)
        init_rl_secs = self._rate_limit_cooldown_secs(browser_active=browser_active) if init_rl else 0
        init_check_mins = 12 if (browser_active and self.progress_check_minutes == 8) else self.progress_check_minutes

        immediate_status = {
            "active": True,
            "switching": False,
            "paused": False,
            "user_active": user_active,
            "presence_conflict": presence_conflict,
            "conflict_warning": conflict_msg,
            "browser_active": browser_active,
            "browser_watcher": self.browser_watcher.last_state,
            "pubsub_connected": self.pubsub_watcher.is_connected(),
            "rate_limited": init_rl,
            "rate_limit_cooldown_secs": init_rl_secs,
            "game": game_name,
            "game_cover_url": chosen_campaign.get("cover_url") or "",
            "selected_game": selected_game_cfg or game_name,
            "queue": queue_cfg,
            "mode": mode_cfg,
            "campaign": camp_name,
            "channel_id": channel.get("channel_id", ""),
            "channel_name": channel["channel_name"],
            "channel_login": channel["channel_login"],
            "stream_id": channel.get("stream_id", ""),
            "stream_title": channel.get("stream_title", ""),
            "verified_drops": bool(channel.get("verified_drops", True)),
            "has_drops_in_title": bool(channel.get("has_drops_in_title", False)),
            "progress_verified": False,
            "minutes_without_progress": 0,
            "progress_check_minutes": init_check_mins,
            "game_id": channel.get("game_id", ""),
            "stream_url": stream_url,
            "viewers": channel["viewers"],
            "minutes_watched": 1,
            "cycle_minutes": self.stream_cycle_minutes,
            "channel_rotation_minutes": self.stream_cycle_minutes,
            "availability_status": "Stream & drops active",
            "user_login": self.client.user_login,
            "user_id": self.client.user_id,
            "switched_at": pre_switched_stat.get("switched_at") or time.time(),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        immediate_status.update(initial_drop_info)
        save_miner_status(immediate_status)

        # Open browser-equivalent stream session only when Chromium is NOT active
        if browser_active:
            broadcast_id = channel.get("stream_id", "")
            sub_playlist_url = ""
        else:
            if not self.client.user_id:
                self.client.validate_session()
            if not self.client.user_id:
                logger.warning("[MINER] Twitch user_id is unknown; watch pings cannot be credited to your account. Re-link Twitch in the Accounts tab.")
            if hasattr(self.client, "open_browser_stream_session"):
                playback_info = self.client.open_browser_stream_session(
                    channel["channel_login"],
                    channel.get("channel_id", ""),
                    game_name=game_name,
                    game_id=channel.get("game_id", ""),
                )
            else:
                playback_info = self.client.get_playback_stream_info(channel["channel_login"])
            broadcast_id = playback_info.get("broadcast_id") or channel.get("stream_id", "")
            sub_playlist_url = playback_info.get("sub_playlist_url")

        # 5. Browser-emulated watch loop under user account (sending heartbeat every ~60s)
        # Watches ONLY this single stream, verifies progress & availability calmly, and rotates channels after 1 hour (60 mins)!
        live_drop_info: Optional[Dict[str, Any]] = dict(initial_drop_info) if isinstance(initial_drop_info, dict) else None
        session_ctx: Optional[Dict[str, Any]] = None
        for minute in range(self.stream_cycle_minutes):
            if self._has_config_changed(cycle_sig):
                self._handle_mid_cycle_swap(channel["channel_name"], game_name)
                return

            browser_active = self._bw_or_none(channel["channel_login"]) is not None
            if pause_when_user_active and (minute + 1) % 5 == 0:
                presence_info = self.client.get_user_presence_info()
                user_active = bool(presence_info.get("is_active"))
                presence_conflict = bool(user_active and not browser_active)
                conflict_msg = ""
                if presence_conflict:
                    avail = presence_info.get("availability") or "ONLINE"
                    act = presence_info.get("activity_type") or "Active"
                    conflict_msg = (
                        f"Twitch detected active viewing on another device/browser ({avail}). "
                        "Twitch only credits drops to 1 stream at a time across your account. "
                        "If drop progress stalls, close other Twitch tabs or mobile apps."
                    )
            elif not pause_when_user_active:
                presence_info = {}
                user_active = False
                presence_conflict = False
                conflict_msg = ""
            else:
                presence_conflict = bool(user_active and not browser_active)
                if not presence_conflict:
                    conflict_msg = ""

            if pause_when_user_active and presence_conflict:
                self._stop_watchers()
                log_event("MINER_LOOP", "paused_user_active_mid_stream", {"channel": channel["channel_login"], "game": game_name})
                logger.info("[MINER] User started using Twitch. Stopping stream viewing immediately to ensure ONLY 1 viewing.")
                save_miner_status({
                    "active": False,
                    "paused": True,
                    "user_active": True,
                    "presence_conflict": True,
                    "browser_active": False,
                    "browser_watcher": self.browser_watcher.last_state,
                    "conflict_warning": "Miner paused: You started using Twitch. Mining will resume automatically when you finish.",
                    "selected_game": selected_game_cfg or game_name,
                    "queue": queue_cfg,
                    "mode": mode_cfg,
                    "message": "Miner paused: You started using Twitch. Mining will resume automatically when you finish.",
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                })
                break

            if not browser_active and (not broadcast_id or not sub_playlist_url):
                playback_info = self.client.get_playback_stream_info(channel["channel_login"])
                broadcast_id = playback_info.get("broadcast_id") or broadcast_id or channel.get("stream_id", "")
                sub_playlist_url = playback_info.get("sub_playlist_url") or sub_playlist_url

            if browser_active:
                logger.debug(
                    "[MINER] Browser watcher is active on %s (@%s); skipping duplicate synthetic Python telemetry.",
                    channel["channel_name"], channel["channel_login"]
                )
                success = True
            else:
                success = self.client.send_minute_watched_heartbeat(
                    channel_id=channel["channel_id"],
                    stream_id=broadcast_id,
                    channel_login=channel["channel_login"],
                    game_name=game_name,
                    game_id=channel.get("game_id"),
                    sub_playlist_url=sub_playlist_url,
                    minutes_logged=1,
                    browser_active=browser_active,
                )

            # Calm ~60s watch interval with gentle random jitter (58.0 to 63.0 seconds)
            jittered_sleep = random.uniform(58.0, 63.0)
            if self._interruptible_sleep(jittered_sleep, cycle_sig):
                self._stop_watchers()
                self._handle_mid_cycle_swap(channel["channel_name"], game_name)
                return

            if self.browser_watcher.is_available():
                self.browser_watcher.tick(
                    channel_login=channel["channel_login"],
                    auth_token=self.client.auth_token,
                    device_id=self.client.device_id,
                    user_login=self.client.user_login,
                    user_id=self.client.user_id,
                    session_id=getattr(self.client, "session_id", ""),
                )
            browser_active = self._bw_or_none(channel["channel_login"]) is not None

            # 1. Throttled DropCurrentSessionContext polling (always minute 0, every 3m, or <=2m remaining)
            est_remaining = (live_drop_info or {}).get("current_drop_remaining")
            try:
                est_rem_val = int(est_remaining) if est_remaining is not None else None
            except (TypeError, ValueError):
                est_rem_val = None
            rate_limited_now = self._is_rate_limited(browser_active=browser_active)
            should_poll_session = (
                not rate_limited_now
                and (
                    minute == 0
                    or (minute + 1) % 3 == 0
                    or (est_rem_val is not None and est_rem_val <= 2)
                    or (not browser_active and self.progress_check_minutes <= 5)
                )
            )
            if should_poll_session:
                fresh_sess = self._fetch_drop_session(channel["channel_id"], channel["channel_login"])
                if fresh_sess:
                    session_ctx = fresh_sess
                    self._last_session_ctx = session_ctx
                    self._persist_inventory_cache(session_ctx=session_ctx)
                elif not session_ctx and isinstance(getattr(self.client, "last_drop_session", None), dict):
                    session_ctx = self.client.last_drop_session

            # 2. Check if the active drop completed during this minute in session context
            sess_w = int((session_ctx or {}).get("currentMinutesWatched") or 0)
            sess_r = int((session_ctx or {}).get("requiredMinutesWatched") or 0)
            drop_completed_now = bool(sess_r > 0 and sess_w >= sess_r)

            # 3. Proactively claim drops: force inventory refresh if drop completed, pass latest session context
            claimed_now = self.claim_pending_drops(
                force=drop_completed_now,
                live_drop_info=live_drop_info,
                session_ctx=session_ctx,
            )

            # 4. Refresh live drop progress for dashboard telemetry
            live_drop_info = self._get_live_drop_progress(
                game_name, camp_name, fallback_camp=chosen_campaign, session_ctx=session_ctx
            )

            # 5. Check if all drops for this campaign/game are now completed!
            if not live_drop_info or not live_drop_info.get("current_drop_required"):
                # Proactively claim any newly completed drops before declaring campaign complete & advancing queue
                self.claim_pending_drops(force=True, session_ctx=session_ctx)
                self._stop_watchers()
                log_event("MINER_LOOP", "campaign_completed", {"game": game_name, "campaign": camp_name})
                logger.info(
                    "[MINER] All watch-time drops for '%s' (%s) are now completed! Advancing queue and swapping immediately...",
                    game_name, camp_name
                )
                updated_cfg = remove_from_mining_queue(game_name)
                next_q = updated_cfg.get("queue", [])
                next_game = next_q[0] if next_q else "Auto-Mine"
                self.last_config_sig = self._get_config_signature()
                save_miner_status({
                    "active": False,
                    "switching": True,
                    "browser_active": False,
                    "browser_watcher": self.browser_watcher.last_state,
                    "game": next_q[0] if next_q else "",
                    "selected_game": next_q[0] if next_q else "",
                    "queue": next_q,
                    "mode": updated_cfg.get("mode", mode_cfg),
                    "message": f"Completed '{game_name}'! Swapping immediately to next in queue: {next_game}...",
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                })
                return

            is_rl = self._is_rate_limited(browser_active=browser_active)

            # Stream & Drops Availability Check: every 15m when Chromium video is actively advancing, else every 5m
            bw_state = self.browser_watcher.last_state if isinstance(getattr(self.browser_watcher, "last_state", None), dict) else {}
            vid_adv = bool(
                browser_active
                and bw_state.get("video_found")
                and not bw_state.get("paused")
                and bw_state.get("playback_advancing", True)
            )
            should_check_avail = (
                ((minute + 1) % 15 == 0 or not success)
                if vid_adv
                else ((minute + 1) % 5 == 0 or (minute + 1) % self.progress_check_minutes == 0 or not success)
            )
            if should_check_avail and not is_rl:
                is_avail, avail_reason = self.client.is_stream_and_drops_available(
                    channel_id=channel["channel_id"],
                    channel_login=channel["channel_login"],
                    game_name=game_name,
                )
                if not is_avail:
                    is_rl = self._is_rate_limited(browser_active=browser_active)
                    if is_rl:
                        logger.warning(
                            "[MINER] Twitch API rate-limited during availability check (%ds cooldown); keeping %s (@%s) watching calmly.",
                            self._rate_limit_cooldown_secs(browser_active=browser_active),
                            channel["channel_name"],
                            channel["channel_login"],
                        )
                    else:
                        self._stop_watchers()
                        log_event("MINER_LOOP", "stream_unavailable", {"channel": channel["channel_login"], "game": game_name, "reason": avail_reason}, level="WARNING")
                        logger.warning(
                            "[MINER] Mining check: stream or drops no longer available on %s (@%s) for '%s' (%s). "
                            "Switching immediately to another drops-enabled channel...",
                            channel["channel_name"], channel["channel_login"], game_name, avail_reason
                        )
                        self._mark_channel_unproductive(channel["channel_login"])
                        self.current_stream = None
                        save_miner_status({
                            "active": False,
                            "switching": True,
                            "browser_active": False,
                            "browser_watcher": self.browser_watcher.last_state,
                            "game": game_name,
                            "selected_game": selected_game_cfg or game_name,
                            "channel_name": "",
                            "channel_login": "",
                            "channel_id": "",
                            "stream_id": "",
                            "stream_url": "",
                            "viewers": 0,
                            "queue": queue_cfg,
                            "mode": mode_cfg,
                            "message": f"{channel['channel_name']} is no longer available ({avail_reason}). Switching channels...",
                            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        })
                        return

            # 5-Minute Progress Watchdog & Status Refresh: verify drop progress is actively increasing on this channel
            if (minute + 1) % 5 == 0 or (minute + 1) % self.progress_check_minutes == 0:
                logger.info(
                    "[MINER] Refreshing stream progress status (5 min check) on %s (@%s) for '%s'...",
                    channel["channel_name"], channel["channel_login"], game_name
                )
                # Only poll full inventory on scheduled interval or when drop completion is expected (and not rate-limited)
                if not is_rl and self._should_poll_inventory(live_drop_info=live_drop_info):
                    try:
                        inv_refresh = self._fetch_inventory()
                        if inv_refresh:
                            self.last_inventory = inv_refresh
                            self.last_inventory_time = time.time()
                            self._persist_inventory_cache(session_ctx=session_ctx)
                    except Exception as inv_err:
                        logger.debug("Inventory refresh during 5m check error: %s", inv_err)

            current_watched = self._get_campaign_total_watched(
                game_name,
                camp_name,
                fallback_camp=chosen_campaign,
                live_drop_info=live_drop_info,
                session_ctx=session_ctx,
            )
            global_now = self._get_global_watched_total(session_ctx)
            delta_global = global_now - baseline_global
            global_progress = delta_global > 0
            baseline_global = max(baseline_global, global_now)
            log_event(
                "MINER_LOOP",
                "minute_progress_check",
                {
                    "minute": minute + 1,
                    "channel": channel["channel_login"],
                    "game": game_name,
                    "baseline_watched": baseline_watched,
                    "current_watched": current_watched,
                    "global_now": global_now,
                    "delta_global": delta_global,
                    "session_drop_id": (session_ctx or {}).get("dropID", "") if isinstance(session_ctx, dict) else "",
                    "session_watched": (session_ctx or {}).get("currentMinutesWatched", None) if isinstance(session_ctx, dict) else None,
                    "claimed_now": claimed_now,
                    "heartbeat_ok": success,
                    "browser_active": browser_active,
                    "rate_limited": is_rl,
                },
            )
            if current_watched > baseline_watched or claimed_now > 0 or global_progress:
                if current_watched > baseline_watched:
                    gained = current_watched - baseline_watched
                elif delta_global > 0 and delta_global < 100000:
                    gained = delta_global
                else:
                    gained = 1
                baseline_watched = max(baseline_watched, current_watched)
                last_progress_minute = minute + 1
                progress_verified = True
                self.campaign_stall_counts[game_name.lower()] = 0
                self.stalled_campaigns.pop(game_name.lower(), None)
                logger.info(
                    "[MINER] Drop progress verified on %s (@%s) for '%s' (+%dm watched, now %dm total).",
                    channel["channel_name"], channel["channel_login"], game_name, gained, current_watched
                )
            else:
                mins_stalled = (minute + 1) - last_progress_minute
                pref_ch_cfg = str(config.get("preferred_channel") or "").lower().strip()
                is_preferred = bool(pref_ch_cfg and str(channel.get("channel_login", "")).lower() == pref_ch_cfg)
                if browser_active and self.progress_check_minutes == 8:
                    stall_threshold = 12
                    preferred_threshold = 15
                else:
                    stall_threshold = self.progress_check_minutes
                    preferred_threshold = 10

                is_rl = self._is_rate_limited(browser_active=browser_active)
                if is_rl:
                    logger.info(
                        "[MINER] Twitch API rate-limit cooldown active (%ds remaining); keeping %s (@%s) watching peacefully without hopping.",
                        self._rate_limit_cooldown_secs(browser_active=browser_active),
                        channel["channel_name"],
                        channel["channel_login"],
                    )
                elif is_preferred and mins_stalled < preferred_threshold:
                    if mins_stalled >= 5 and mins_stalled % 5 == 0:
                        logger.info(
                            "[MINER] User-selected channel %s (@%s) is active; giving up to %dm for Twitch drop progress to register (stalled %dm).",
                            channel["channel_name"], channel["channel_login"], preferred_threshold, mins_stalled
                        )
                elif mins_stalled >= (preferred_threshold if is_preferred else stall_threshold):
                    # Cache-busted inventory refresh before declaring stall to prevent false positives from edge cache delay
                    try:
                        fresh_inv = self._fetch_inventory()
                        if fresh_inv:
                            self.last_inventory = fresh_inv
                            self.last_inventory_time = time.time()
                        fresh_sess = self._fetch_drop_session(channel["channel_id"], channel["channel_login"])
                        if fresh_sess:
                            session_ctx = fresh_sess
                        if fresh_inv or fresh_sess:
                            self._persist_inventory_cache(session_ctx=session_ctx)
                        fresh_drop_info = self._get_live_drop_progress(
                            game_name, camp_name, fallback_camp=chosen_campaign, session_ctx=session_ctx
                        )
                        fresh_watched = self._get_campaign_total_watched(
                            game_name,
                            camp_name,
                            fallback_camp=chosen_campaign,
                            live_drop_info=fresh_drop_info,
                            session_ctx=session_ctx,
                        )
                        fresh_global = self._get_global_watched_total(session_ctx)
                        if fresh_watched > baseline_watched or (fresh_global - baseline_global) > 0:
                            current_watched = max(current_watched, fresh_watched)
                            gained = current_watched - baseline_watched if current_watched > baseline_watched else 1
                            baseline_watched = max(baseline_watched, current_watched)
                            baseline_global = max(baseline_global, fresh_global)
                            last_progress_minute = minute + 1
                            progress_verified = True
                            self.campaign_stall_counts[game_name.lower()] = 0
                            self.stalled_campaigns.pop(game_name.lower(), None)
                            logger.info(
                                "[MINER] Drop progress verified on fresh retry for %s (@%s) for '%s' (+%dm watched, now %dm total).",
                                channel["channel_name"], channel["channel_login"], game_name, gained, current_watched
                            )
                            continue
                    except Exception as retry_err:
                        logger.debug("Stall verification retry error: %s", retry_err)

                    is_rl = self._is_rate_limited(browser_active=browser_active)
                    if is_rl:
                        logger.info(
                            "[MINER] Twitch API rate-limit cooldown triggered during stall retry (%ds remaining); keeping %s (@%s) watching peacefully.",
                            self._rate_limit_cooldown_secs(browser_active=browser_active),
                            channel["channel_name"],
                            channel["channel_login"],
                        )
                    else:
                        try:
                            self.pubsub_watcher.stop()
                        except Exception:
                            pass
                        if is_preferred:
                            logger.warning(
                                "[MINER] User-selected channel %s (@%s) produced no drop progress after %dm. Clearing preferred channel and switching to another drops channel.",
                                channel["channel_name"], channel["channel_login"], mins_stalled
                            )
                            try:
                                cfg = load_mining_config()
                                if cfg.get("preferred_channel"):
                                    cfg["preferred_channel"] = ""
                                    cfg["updated_at"] = time.time()
                                    os.makedirs(DATA_DIR, exist_ok=True)
                                    tmp_cfg = f"{CONFIG_FILE}.tmp.{os.getpid()}"
                                    with open(tmp_cfg, "w", encoding="utf-8") as cf:
                                        json.dump(cfg, cf, indent=2)
                                    os.replace(tmp_cfg, CONFIG_FILE)
                            except Exception:
                                pass
                        log_event(
                            "MINER_LOOP",
                            "channel_stalled",
                            {
                                "channel": channel["channel_login"],
                                "game": game_name,
                                "mins_stalled": mins_stalled,
                                "watched": current_watched,
                                "presence_conflict": presence_conflict,
                                "was_preferred": is_preferred,
                            },
                            level="WARNING",
                        )
                        if presence_conflict:
                            logger.warning(
                                "[MINER] Drop progress stalled after %d minutes while an external Twitch session was active (%s). "
                                "Twitch likely routed drop watch credit to the external browser/app instead of this miner.",
                                mins_stalled, presence_info.get("availability", "ONLINE")
                            )
                        logger.warning(
                            "[MINER] No drop progress increase after %d minutes on %s (@%s) for '%s' (watched remained at %dm). "
                            "Marking channel unproductive and switching to another Drops channel immediately!",
                            mins_stalled, channel["channel_name"], channel["channel_login"], game_name, current_watched
                        )
                        self._mark_channel_unproductive(channel["channel_login"], force=is_preferred)
                        stall_cnt = self.campaign_stall_counts.get(game_name.lower(), 0) + 1
                        self.campaign_stall_counts[game_name.lower()] = stall_cnt
                        if stall_cnt >= 4:
                            self.stalled_campaigns[game_name.lower()] = time.time()
                            logger.warning(
                                "[MINER] Campaign '%s' failed to gain progress across %d channels in a row; "
                                "placing on 30-minute cooldown so other eligible campaigns can be mined.",
                                game_name, stall_cnt
                            )
                        self.current_stream = None
                        save_miner_status({
                            "active": False,
                            "switching": True,
                            "browser_active": False,
                            "browser_watcher": self.browser_watcher.last_state,
                            "game": game_name,
                            "selected_game": selected_game_cfg or game_name,
                            "channel_name": "",
                            "channel_login": "",
                            "channel_id": "",
                            "stream_id": "",
                            "stream_url": "",
                            "viewers": 0,
                            "queue": queue_cfg,
                            "mode": mode_cfg,
                            "message": (
                                f"No drop progress increase after {mins_stalled} mins on {channel['channel_name']} (@{channel['channel_login']}). "
                                f"Switching immediately to a verified Drops channel..."
                            ),
                            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        })
                        return

            # Re-verify config hasn't changed while claiming/fetching inventory
            if self._has_config_changed(cycle_sig):
                self._handle_mid_cycle_swap(channel["channel_name"], game_name)
                return

            mins_without_prog = (minute + 1) - last_progress_minute
            eff_check_mins = 12 if (browser_active and self.progress_check_minutes == 8) else self.progress_check_minutes
            next_check_in = max(0, eff_check_mins - (mins_without_prog % eff_check_mins))
            is_rl = self._is_rate_limited(browser_active=browser_active)
            cooldown_secs = self._rate_limit_cooldown_secs(browser_active=browser_active) if is_rl else 0
            current_status = {
                "active": True,
                "switching": False,
                "paused": False,
                "user_active": user_active,
                "presence_conflict": presence_conflict,
                "conflict_warning": conflict_msg,
                "browser_active": browser_active,
                "browser_watcher": self.browser_watcher.last_state,
                "pubsub_connected": self.pubsub_watcher.is_connected(),
                "rate_limited": is_rl,
                "rate_limit_cooldown_secs": cooldown_secs,
                "game": game_name,
                "selected_game": selected_game_cfg or game_name,
                "queue": queue_cfg,
                "mode": mode_cfg,
                "campaign": camp_name,
                "channel_id": channel.get("channel_id", ""),
                "channel_name": channel["channel_name"],
                "channel_login": channel["channel_login"],
                "stream_id": broadcast_id,
                "stream_title": channel.get("stream_title", ""),
                "verified_drops": bool(channel.get("verified_drops", True)),
                "has_drops_in_title": bool(channel.get("has_drops_in_title", False)),
                "progress_verified": progress_verified,
                "minutes_without_progress": mins_without_prog,
                "progress_check_minutes": eff_check_mins,
                "next_progress_check_in": next_check_in,
                "last_progress_check_minute": minute + 1,
                "game_id": channel.get("game_id", ""),
                "stream_url": stream_url,
                "viewers": channel["viewers"],
                "minutes_watched": minute + 1,
                "cycle_minutes": self.stream_cycle_minutes,
                "channel_rotation_minutes": self.stream_cycle_minutes,
                "availability_status": "Stream & drops active",
                "user_login": self.client.user_login,
                "user_id": self.client.user_id,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            if live_drop_info:
                current_status.update(live_drop_info)
            save_miner_status(current_status)

            if success:
                drop_prog_str = ""
                if live_drop_info.get("current_drop_required"):
                    drop_prog_str = (
                        f" | Drop: {live_drop_info.get('current_drop_name')} "
                        f"[{live_drop_info.get('current_drop_watched', 0)}/{live_drop_info.get('current_drop_required', 0)}m "
                        f"({live_drop_info.get('current_drop_percent', 0)}%)]"
                    )
                logger.info(
                    "[MINER] Heartbeat minute %d/%d completed for %s on channel %s%s",
                    minute + 1, self.stream_cycle_minutes, game_name, channel["channel_name"], drop_prog_str
                )
            else:
                logger.warning("[MINER] Heartbeat returned non-204, verifying stream status...")

        # Completed full watch cycle on this streamer: rotate to another drops-enabled channel (keeping browser alive)!
        try:
            self.pubsub_watcher.stop()
        except Exception:
            pass
        log_event("MINER_LOOP", "cycle_rotation", {"channel": channel["channel_login"], "game": game_name, "minutes": self.stream_cycle_minutes})
        logger.info(
            "[MINER] Completed 1-hour watch cycle (%d/%d minutes) on %s (@%s) for '%s'. Rotating to next channel to keep drops active and fresh...",
            self.stream_cycle_minutes, self.stream_cycle_minutes, channel["channel_name"], channel["channel_login"], game_name
        )
        self._mark_channel_rotated(channel["channel_login"])
        self.current_stream = None
        save_miner_status({
            "active": False,
            "switching": True,
            "browser_active": False,
            "browser_watcher": self.browser_watcher.last_state,
            "game": game_name,
            "selected_game": selected_game_cfg or game_name,
            "queue": queue_cfg,
            "mode": mode_cfg,
            "channel_name": "",
            "channel_login": "",
            "channel_id": "",
            "stream_id": "",
            "stream_url": "",
            "viewers": 0,
            "message": f"Completed 1-hour cycle on {channel['channel_name']}. Switching to next channel for {game_name}...",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })

    def start(self):
        """Start the miner daemon."""
        logger.info("Starting Twitch Drops Miner Daemon...")
        if not acquire_pid_lock():
            logger.critical("Aborting startup: Another Twitch Drops Miner process is already active. Only 1 viewing instance is allowed.")
            sys.exit(1)

        atexit.register(release_pid_lock)

        def handle_signal(sig, frame):
            logger.info("Received termination signal (%s). Exiting gracefully...", sig)
            log_event("MINER_LOOP", "signal_stop", {"signal": str(sig)})
            self.running = False
            self.current_stream = None
            self._stop_watchers()
            release_pid_lock()
            save_miner_status({
                "active": False,
                "browser_active": False,
                "browser_watcher": self.browser_watcher.last_state,
                "channel_name": "",
                "channel_login": "",
                "channel_id": "",
                "stream_id": "",
                "stream_url": "",
                "viewers": 0,
                "message": "Miner stopped by system signal.",
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            sys.exit(0)

        try:
            signal.signal(signal.SIGINT, handle_signal)
            signal.signal(signal.SIGTERM, handle_signal)
        except Exception:
            pass

        self._allow_token_reload = True
        self.running = True
        if self.client.validate_session():
            logger.info(
                "Twitch session valid! Mining as: %s (ID: %s) [Single viewing & Queue enforced]",
                self.client.user_login, self.client.user_id
            )
        else:
            logger.warning("Initial Twitch session validation did not succeed yet; daemon will stay alive and retry automatically.")

        while self.running:
            try:
                self.run_cycle()
            except KeyboardInterrupt:
                logger.info("Stopping miner daemon upon user request.")
                self.running = False
                release_pid_lock()
                save_miner_status({"active": False, "message": "Miner stopped by user."})
                break
            except Exception as err:
                logger.error("Unexpected error in mining loop: %s. Retrying in 60s...", err, exc_info=True)
                save_miner_status({"active": False, "message": f"Error: {err}"})
                time.sleep(60)

        release_pid_lock()
