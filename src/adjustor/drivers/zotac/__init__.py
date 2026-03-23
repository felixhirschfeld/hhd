from __future__ import annotations

import logging
import os
import time
from typing import Sequence

from hhd.plugins import Config, Context, Event, HHDPlugin, load_relative_yaml

from adjustor.i18n import _

logger = logging.getLogger(__name__)

APPLY_DELAY = 0.7
TDP_DELAY = 0.1
SLEEP_DELAY = 4

ZOTAC_PRODUCT_NAMES = {"ZOTAC GAMING ZONE"}
ZOTAC_BOARD_NAMES = {"G0A1W", "G1A1W"}

PLATFORM_PROFILE_ROOT = "/sys/class/platform-profile/zotac_zone_platform"
PLATFORM_PROFILE_CHOICES_FN = os.path.join(PLATFORM_PROFILE_ROOT, "choices")
PLATFORM_PROFILE_FN = os.path.join(PLATFORM_PROFILE_ROOT, "profile")

FW_ATTR_ROOT = "/sys/class/firmware-attributes/zotac_zone_platform/attributes"
PL1_ROOT = os.path.join(FW_ATTR_ROOT, "ppt_pl1_spl")
PL2_ROOT = os.path.join(FW_ATTR_ROOT, "ppt_pl2_sppt")
PL3_ROOT = os.path.join(FW_ATTR_ROOT, "ppt_pl3_fppt")

PL1_CURRENT_FN = os.path.join(PL1_ROOT, "current_value")
PL2_CURRENT_FN = os.path.join(PL2_ROOT, "current_value")
PL3_CURRENT_FN = os.path.join(PL3_ROOT, "current_value")

PL1_MIN_FN = os.path.join(PL1_ROOT, "min_value")
PL2_MIN_FN = os.path.join(PL2_ROOT, "min_value")
PL3_MIN_FN = os.path.join(PL3_ROOT, "min_value")

PL1_MAX_FN = os.path.join(PL1_ROOT, "max_value")
PL2_MAX_FN = os.path.join(PL2_ROOT, "max_value")
PL3_MAX_FN = os.path.join(PL3_ROOT, "max_value")

PRESET_PROFILES = {
    "quiet": ("low-power", "power", 5),
    "balanced": ("balanced", "balanced", 12),
    "performance": ("performance", "performance", 28),
}
CUSTOM_PROFILE_ORDER = ("custom", "balanced-performance", "performance", "balanced")


def _matches_zotac_handheld(product_name: str, board_name: str) -> bool:
    return product_name in ZOTAC_PRODUCT_NAMES or board_name in ZOTAC_BOARD_NAMES


def _read_int(path: str) -> int | None:
    try:
        with open(path, "r") as f:
            return int(f.read().strip())
    except Exception as e:
        logger.error(f"Failed reading integer from '{path}': {e}")
        return None


def _write_int(path: str, value: int) -> bool:
    try:
        with open(path, "w") as f:
            f.write(f"{value}\n")
        return True
    except Exception as e:
        logger.error(f"Failed writing integer to '{path}': {e}")
        return False


def _read_profile_choices() -> list[str]:
    try:
        with open(PLATFORM_PROFILE_CHOICES_FN, "r") as f:
            raw = f.read().strip()
        return raw.replace(",", " ").split()
    except Exception as e:
        logger.error(f"Failed reading Zotac profile choices: {e}")
        return []


def _set_platform_profile(profile: str) -> bool:
    try:
        logger.info(f"Setting Zotac platform profile to '{profile}'")
        with open(PLATFORM_PROFILE_FN, "w") as f:
            f.write(profile)
        return True
    except Exception as e:
        logger.error(f"Failed setting Zotac platform profile '{profile}': {e}")
        return False


def _has_zotac_power_support() -> bool:
    return os.path.exists(PLATFORM_PROFILE_ROOT) and os.path.exists(PL1_ROOT)


def _choose_custom_profile(available_profiles: list[str]) -> str | None:
    for profile in CUSTOM_PROFILE_ORDER:
        if profile in available_profiles:
            return profile
    return None


def _intersect_power_limit_ranges(
    pl1: tuple[int, int], pl2: tuple[int, int], pl3: tuple[int, int]
) -> tuple[int, int] | None:
    minimum = max(pl1[0], pl2[0], pl3[0])
    maximum = min(pl1[1], pl2[1], pl3[1])
    if minimum > maximum:
        return None
    return minimum, maximum


def _get_custom_tdp_window() -> tuple[int, int] | None:
    required = [
        PL1_CURRENT_FN,
        PL2_CURRENT_FN,
        PL3_CURRENT_FN,
        PL1_MIN_FN,
        PL2_MIN_FN,
        PL3_MIN_FN,
        PL1_MAX_FN,
        PL2_MAX_FN,
        PL3_MAX_FN,
    ]
    for path in required:
        if not os.path.exists(path):
            return None

    values = {path: _read_int(path) for path in required}
    if any(value is None for value in values.values()):
        return None

    return _intersect_power_limit_ranges(
        (values[PL1_MIN_FN], values[PL1_MAX_FN]),  # type: ignore[arg-type]
        (values[PL2_MIN_FN], values[PL2_MAX_FN]),  # type: ignore[arg-type]
        (values[PL3_MIN_FN], values[PL3_MAX_FN]),  # type: ignore[arg-type]
    )


class ZotacDriverPlugin(HHDPlugin):
    @classmethod
    def autodetect(
        cls, product_name: str, board_name: str
    ) -> "ZotacDriverPlugin | None":
        if not _matches_zotac_handheld(product_name, board_name):
            return None

        limits = _get_autodetect_limits()
        if not limits:
            return None

        plugin = cls()
        plugin.min_tdp, plugin.default_tdp, plugin.max_tdp = limits
        return plugin

    def __init__(self) -> None:
        self.name = "adjustor_zotac"
        self.priority = 6
        self.log = "adjz"
        self.enabled = False
        self.initialized = False
        self.startup = True
        self.old_conf = None
        self.mode = None
        self.queue_tdp = None
        self.new_tdp = None
        self.new_mode = None
        self.old_target = None
        self.sys_tdp = False
        self.custom_limits = None
        self.custom_profile = None
        self.min_tdp = PRESET_PROFILES["quiet"][2]
        self.default_tdp = PRESET_PROFILES["balanced"][2]
        self.max_tdp = PRESET_PROFILES["performance"][2]

    def settings(self):
        if not self.enabled:
            self.initialized = False
            self.old_conf = None
            self.startup = True
            self.custom_limits = None
            self.custom_profile = None
            return {}

        self.initialized = True
        out = {"tdp": {"zotac": load_relative_yaml("settings.yml")}}

        out["tdp"]["zotac"]["children"]["tdp"]["modes"]["quiet"]["unit"] = (
            f"{PRESET_PROFILES['quiet'][2]}W"
        )
        out["tdp"]["zotac"]["children"]["tdp"]["modes"]["balanced"]["unit"] = (
            f"{PRESET_PROFILES['balanced'][2]}W"
        )
        out["tdp"]["zotac"]["children"]["tdp"]["modes"]["performance"]["unit"] = (
            f"{PRESET_PROFILES['performance'][2]}W"
        )

        limits = _get_custom_tdp_window()
        profile = _choose_custom_profile(_read_profile_choices())
        self.custom_limits = limits
        self.custom_profile = profile
        if not limits or not profile:
            del out["tdp"]["zotac"]["children"]["tdp"]["modes"]["custom"]
            return out

        min_tdp, max_tdp = limits
        default_tdp = min(max(PRESET_PROFILES["balanced"][2], min_tdp), max_tdp)
        custom = out["tdp"]["zotac"]["children"]["tdp"]["modes"]["custom"]
        custom["unit"] = f"→ {max_tdp}W"
        custom["children"]["tdp"]["min"] = min_tdp
        custom["children"]["tdp"]["max"] = max_tdp
        custom["children"]["tdp"]["default"] = default_tdp

        return out

    def open(self, emit, context: Context):
        self.emit = emit

    def update(self, conf: Config):
        self.enabled = conf["hhd.settings.tdp_ready"].to(bool)

        if not self.enabled or not self.initialized:
            self.old_conf = None
            self.startup = True
            return

        if not self.old_conf:
            self.old_conf = conf["tdp.zotac"]
            return

        curr = time.perf_counter()
        new_target = None
        limits = self.custom_limits
        custom_profile = self.custom_profile

        new_tdp = self.new_tdp
        self.new_tdp = None
        new_mode = self.new_mode
        self.new_mode = None

        if new_tdp is not None and limits:
            mode = "custom"
            conf["tdp.zotac.tdp.mode"] = mode
        elif new_mode:
            mode = new_mode
            conf["tdp.zotac.tdp.mode"] = mode
        else:
            mode = conf["tdp.zotac.tdp.mode"].to(str)

        if mode == "custom" and (not limits or not custom_profile):
            logger.warning("Zotac custom TDP requested without valid custom support.")
            mode = "balanced"
            conf["tdp.zotac.tdp.mode"] = mode

        self.mode = mode

        tdp_reset = False
        if mode is not None and mode != self.old_conf["tdp.mode"].to(str):
            if new_tdp is None:
                self.sys_tdp = False
            tdp_reset = True

        if mode is not None and self.startup:
            tdp_reset = True

        if tdp_reset and mode != "custom":
            profile, energy, _steady = PRESET_PROFILES[mode]
            if _set_platform_profile(profile):
                new_target = energy

        tdp_set = False
        if mode == "custom" and limits:
            min_tdp, max_tdp = limits
            if new_tdp is not None:
                steady = new_tdp
                conf["tdp.zotac.tdp.custom.tdp"] = steady
            else:
                steady = conf["tdp.zotac.tdp.custom.tdp"].to(int)

            if steady < min_tdp:
                steady = min_tdp
                conf["tdp.zotac.tdp.custom.tdp"] = steady
            elif steady > max_tdp:
                steady = max_tdp
                conf["tdp.zotac.tdp.custom.tdp"] = steady

            steady_updated = steady != self.old_conf["tdp.custom.tdp"].to(int)
            if not new_tdp and steady_updated:
                self.sys_tdp = False

            steady_updated |= tdp_reset
            if self.startup or steady_updated:
                self.queue_tdp = curr + APPLY_DELAY

            tdp_set = self.queue_tdp is not None and self.queue_tdp < curr
            if tdp_set:
                _set_platform_profile(custom_profile)

                ok = True
                ok &= _write_int(PL1_CURRENT_FN, steady)
                time.sleep(TDP_DELAY)
                ok &= _write_int(PL2_CURRENT_FN, steady)
                time.sleep(TDP_DELAY)
                ok &= _write_int(PL3_CURRENT_FN, steady)
                self.queue_tdp = None

                if ok:
                    if steady < PRESET_PROFILES["balanced"][2]:
                        new_target = "power"
                    elif steady < PRESET_PROFILES["performance"][2]:
                        new_target = "balanced"
                    else:
                        new_target = "performance"

        if new_target and new_target != self.old_target:
            self.old_target = new_target
            self.emit({"type": "energy", "status": new_target})

        if self.sys_tdp:
            conf["tdp.zotac.sys_tdp"] = _("Steam is controlling TDP")
        else:
            conf["tdp.zotac.sys_tdp"] = ""

        self.old_conf = conf["tdp.zotac"]
        if self.startup:
            self.startup = False

    def notify(self, events: Sequence[Event]):
        for ev in events:
            if ev["type"] == "tdp":
                if (
                    (self.custom_limits is None or self.custom_profile is None)
                    and ev["tdp"] is not None
                ):
                    logger.warning("Ignoring external TDP event for Zotac without custom support.")
                    continue
                self.new_tdp = ev["tdp"]
                self.sys_tdp = ev["tdp"] is not None
            elif ev["type"] == "ppd":
                if ev["status"] == "power":
                    self.new_mode = "quiet"
                elif ev["status"] == "balanced":
                    self.new_mode = "balanced"
                elif ev["status"] == "performance":
                    self.new_mode = "performance"
            elif ev["type"] == "special" and ev.get("event", None) == "wakeup":
                logger.info(
                    f"Waking up from sleep, resetting TDP after {SLEEP_DELAY} seconds."
                )
                self.queue_tdp = time.perf_counter() + SLEEP_DELAY

    def close(self):
        pass


def _get_autodetect_limits() -> tuple[int, int, int] | None:
    if not _has_zotac_power_support():
        return None

    default_tdp = PRESET_PROFILES["balanced"][2]
    custom_window = _get_custom_tdp_window()
    if custom_window:
        min_tdp, max_tdp = custom_window
        return (min_tdp, min(max(default_tdp, min_tdp), max_tdp), max_tdp)

    return (
        PRESET_PROFILES["quiet"][2],
        default_tdp,
        PRESET_PROFILES["performance"][2],
    )
