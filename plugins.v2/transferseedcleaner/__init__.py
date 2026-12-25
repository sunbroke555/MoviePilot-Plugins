"""Remove MoviePilot V2/V3 downloader tasks after their media files have been safely organized."""

import math
import os
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from apscheduler.triggers.interval import IntervalTrigger
from fastapi import Depends

from app.core.config import settings
from app.core.event import Event, eventmanager
from app.db.downloadhistory_oper import DownloadHistoryOper
from app.db.transferhistory_oper import TransferHistoryOper
from app.db.user_oper import get_current_active_superuser
from app.helper.downloader import DownloaderHelper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import EventType

from .safety import _file_map, _path, _value, inspect_candidate


class TransferSeedCleaner(_PluginBase):
    """Queue transfer events and sweep completed torrents before cleanup."""

    plugin_name = "整理后清理做种"
    plugin_desc = "确认整种已安全入库后，删除下载器任务和下载文件。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/clean.png"
    plugin_version = "1.4.2"
    plugin_author = "sunbroke555"
    author_url = "https://github.com/sunbroke555"
    plugin_config_prefix = "transferseedcleaner_"
    plugin_order = 50
    auth_level = 1

    _enabled = False
    _dry_run = True
    _allow_missing_targets = False
    _interval_minutes = 10
    _downloaders = frozenset()
    _waiting_reason = "待检查"
    _waiting_reasons = frozenset({
        _waiting_reason, "等待整理流程结束", "等待最后一次整理后缓冲时间",
        "等待整理后缓冲时间", "已收到整理成功记录，等待定时复核",
    })

    def init_plugin(self, config: dict = None):
        """Apply validated settings while keeping pending work across reloads."""
        config = config or {}
        self._enabled = bool(config.get("enabled", False))
        self._dry_run = bool(config.get("dry_run", True))
        self._allow_missing_targets = config.get("allow_missing_targets") is True
        self._interval_minutes = self._bounded_int(config.get("interval_minutes"), 10, 1, 1440)
        selected = config.get("downloaders") or []
        if isinstance(selected, str):
            selected = [selected]
        self._downloaders = frozenset(
            name.strip() for name in selected if isinstance(name, str) and name.strip()
        ) if isinstance(selected, (list, tuple, set)) else frozenset()
        if not hasattr(self, "_pending_lock"):
            self._pending_lock = threading.RLock()
        if not hasattr(self, "_scan_lock"):
            self._scan_lock = threading.Lock()

    @staticmethod
    def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
        """Keep UI values within a safe range even if config is edited directly."""
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return default
        return min(max(parsed, minimum), maximum)

    def get_state(self) -> bool:
        """Show whether automatic reconciliation is enabled."""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """This plugin does not expose a remote command."""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """Expose the manual scan through MoviePilot's authenticated API."""
        return [{
            "path": "/run_now",
            "endpoint": self.run_now,
            "methods": ["POST"],
            "auth": "bear",
            "dependencies": [Depends(get_current_active_superuser)],
            "summary": "立即检查并清理待处理种子",
        }]

    def run_now(self) -> dict:
        """Use the same checks, preview mode and lock as the scheduled scan."""
        return self.scan_pending()

    def get_service(self) -> List[Dict[str, Any]]:
        """Ask MoviePilot to recheck queued and completed torrents at a fixed interval."""
        if not self._enabled:
            return []
        return [{
            "id": f"{self.__class__.__name__}.scan_pending",
            "name": "整理后清理做种复核",
            "trigger": IntervalTrigger(minutes=self._interval_minutes),
            "func": self.scan_pending,
            "kwargs": {},
        }]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """Present deletion and timing choices in MoviePilot's V2/V3 form format."""
        try:
            downloader_options = [
                {"title": name, "value": name}
                for name, config in DownloaderHelper().get_configs().items()
                if getattr(config, "type", None) in ("qbittorrent", "transmission")
            ]
        except Exception as error:
            logger.warning(f"整理后清理做种：无法读取下载器选项：{error}")
            downloader_options = []
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {"component": "VSelect", "props": {
                                    "model": "downloaders", "label": "允许清理的下载器",
                                    "items": downloader_options, "multiple": True,
                                    "chips": True, "clearable": True,
                                    "hint": "只清理选中的下载器；不选择则不会清理。",
                                    "persistent-hint": True,
                                }},
                            ]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {"component": "VSwitch", "props": {
                                    "model": "enabled", "label": "启用插件",
                                }},
                            ]},
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {"component": "VSwitch", "props": {
                                    "model": "dry_run", "label": "预览模式（不删除）",
                                }},
                            ]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {"component": "VSwitch", "props": {
                                    "model": "allow_missing_targets", "label": "允许整理目标缺失时清理",
                                    "hint": "默认关闭。确认整理后的文件已搬走时可开启；若文件实际已丢失，也会按成功整理记录清理下载数据。",
                                    "persistent-hint": True,
                                }},
                            ]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {"component": "VTextField", "props": {
                                    "model": "interval_minutes", "label": "自动清理间隔（分钟）",
                                    "type": "number", "min": 1, "max": 1440,
                                    "hint": "每隔多久检查一次待处理及已整理完成的种子；满足条件时执行清理。",
                                    "persistent-hint": True,
                                }},
                            ]},
                        ],
                    },
                    {"component": "VAlert", "props": {
                        "type": "warning", "variant": "tonal",
                        "text": "关闭预览后，符合条件的种子任务和下载文件会一起删除。软链接、整理失败和共享数据会跳过。",
                    }},
                ],
            },
        ], {
            "enabled": False,
            "dry_run": True,
            "allow_missing_targets": False,
            "downloaders": [],
            "interval_minutes": 10,
        }

    def get_page(self) -> List[dict]:
        """Render the A+B hybrid dashboard: status bar, 4 KPI cards, and compact ops table."""
        pending = sorted(self._load_pending(), key=lambda item: float(item["last_event"]), reverse=True)
        history = list(reversed((self.get_data("history") or [])[-100:]))
        for item in pending:
            self._refresh_pending_metadata(item)
        for item in history:
            item["name"] = item.get("name") or self._history_name(item)
            if "organized_names" not in item:
                item["organized_names"] = self._history_organized_names(item) or []
        running = self._scan_lock.locked()
        can_run = self._enabled and not running and bool(self._downloaders)
        last_run = self.get_data("last_run") or {}
        group = f"tsc-page-{uuid4().hex}"
        history_id, pending_id = f"{group}-history", f"{group}-pending"
        downloaders = sorted(
            {
                str(item.get("downloader") or "").strip()
                for item in (*history, *pending)
                if item.get("downloader")
            }
            | set(self._downloaders)
        )
        filter_downloaders = downloaders if len(downloaders) > 1 else []

        root_content: List[dict] = [
            {"component": "style", "text": self._page_styles(group, history_id, pending_id, filter_downloaders)},
            self._header_bar(running=running, can_run=can_run, last_run=last_run),
            self._kpi_cards(pending=pending, history=history, last_run=last_run),
            self._record_tabs(group, history_id, pending_id, history, pending, filter_downloaders),
        ]
        return [{
            "component": "div",
            "props": {"id": group, "class": "tsc-root"},
            "content": root_content,
        }]

    @staticmethod
    def _page_styles(
        group: str, history_id: str, pending_id: str, filter_downloaders: List[str] = ()
    ) -> str:
        """Build theme-aware CSS scoped strictly to this plugin page container."""
        p = f"#{group}"
        dl_rules = ""
        if filter_downloaders:
            dl_all_id = f"{group}-dl-all"
            dl_lines = [
                f'#{dl_all_id}:checked ~ .tsc-tab-bar label[for="{dl_all_id}"] {{\n'
                "  background: rgba(var(--v-theme-primary), .16);\n"
                "  color: rgb(var(--v-theme-primary));\n"
                "  border-color: rgba(var(--v-theme-primary), .40);\n"
                "  font-weight: 600;\n}",
                f'#{dl_all_id}:focus-visible ~ .tsc-tab-bar label[for="{dl_all_id}"] {{\n'
                "  outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 1px;\n}",
            ]
            for idx in range(len(filter_downloaders)):
                dl_id = f"{group}-dl-{idx}"
                dl_lines.append(
                    f'#{dl_id}:checked ~ .tsc-tab-bar label[for="{dl_id}"] {{\n'
                    "  background: rgba(var(--v-theme-primary), .16);\n"
                    "  color: rgb(var(--v-theme-primary));\n"
                    "  border-color: rgba(var(--v-theme-primary), .40);\n"
                    "  font-weight: 600;\n}"
                )
                dl_lines.append(
                    f'#{dl_id}:focus-visible ~ .tsc-tab-bar label[for="{dl_id}"] {{\n'
                    "  outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 1px;\n}"
                )
                dl_lines.append(
                    f"#{dl_id}:checked ~ .record-history .tsc-row:not(.tsc-row-head):not(.tsc-dl-{idx}),\n"
                    f"#{dl_id}:checked ~ .record-pending .tsc-row:not(.tsc-row-head):not(.tsc-dl-{idx}) {{\n"
                    "  display: none;\n}"
                )
                dl_lines.append(
                    f"#{dl_id}:checked ~ .record-history .tsc-empty-dl-{idx},\n"
                    f"#{dl_id}:checked ~ .record-pending .tsc-empty-dl-{idx} {{\n"
                    "  display: block;\n}"
                )
            dl_rules = "\n" + "\n".join(dl_lines) + "\n"
        return f"""
{p} {{ display: grid; gap: 14px; font-size: 13px; color: rgb(var(--v-theme-on-surface)); }}
{p} .tsc-wrap {{ white-space: normal; overflow-wrap: anywhere; word-break: break-word; }}
{p} .tsc-mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }}
{p} .tsc-muted {{ color: rgba(var(--v-theme-on-surface), .68); }}
{p} .tsc-subtle {{ color: rgba(var(--v-theme-on-surface), .50); }}
{p} .tsc-header {{
  padding: 13px 16px; border-radius: 12px;
  background: rgba(var(--v-theme-on-surface), .04);
  border: 1px solid rgba(var(--v-theme-on-surface), .10);
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
}}
{p} .tsc-chips {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
{p} .tsc-actions {{ display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }}
{p} .tsc-chip {{
  display: inline-flex; align-items: center; gap: 5px;
  font-size: 12px; font-weight: 600; padding: 3px 10px; border-radius: 999px; white-space: nowrap;
  background: rgba(var(--v-theme-on-surface), .08); color: rgba(var(--v-theme-on-surface), .78);
}}
{p} .tsc-chip-sm {{ font-size: 11.5px; padding: 2px 9px; }}
{p} .tsc-chip-success {{ background: rgba(var(--v-theme-success), .15); color: rgb(var(--v-theme-success)); }}
{p} .tsc-chip-warning {{ background: rgba(var(--v-theme-warning), .16); color: rgb(var(--v-theme-warning)); }}
{p} .tsc-chip-error {{ background: rgba(var(--v-theme-error), .15); color: rgb(var(--v-theme-error)); }}
{p} .tsc-chip-info {{ background: rgba(var(--v-theme-info), .15); color: rgb(var(--v-theme-info)); }}
{p} .tsc-chip-primary {{ background: rgba(var(--v-theme-primary), .15); color: rgb(var(--v-theme-primary)); }}
{p} .tsc-dot {{ width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }}
{p} .tsc-kpis {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }}
@media (max-width: 720px) {{ {p} .tsc-kpis {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} }}
{p} .tsc-kpi {{
  padding: 13px 15px; border-radius: 12px;
  background: rgba(var(--v-theme-on-surface), .025);
  border: 1px solid rgba(var(--v-theme-on-surface), .10);
  display: flex; flex-direction: column; gap: 4px;
}}
{p} .tsc-kpi-label {{ font-size: 12px; color: rgba(var(--v-theme-on-surface), .65); }}
{p} .tsc-kpi-num {{ font-size: 23px; font-weight: 700; line-height: 1.15; letter-spacing: -0.02em; }}
{p} .tsc-kpi-sub {{ font-size: 11.5px; color: rgba(var(--v-theme-on-surface), .50); }}
{p} .tsc-c-success {{ color: rgb(var(--v-theme-success)); }}
{p} .tsc-c-warning {{ color: rgb(var(--v-theme-warning)); }}
{p} .tsc-c-error {{ color: rgb(var(--v-theme-error)); }}
{p} .tsc-c-info {{ color: rgb(var(--v-theme-info)); }}
{p} .tsc-c-primary {{ color: rgb(var(--v-theme-primary)); }}
{p} .tsc-tabs-wrap {{ position: relative; }}
{p} .tsc-tabs-wrap > input {{ position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }}
{p} .tsc-alert {{
  display: none; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;
  padding: 10px 14px; margin-bottom: 12px; border-radius: 10px;
  background: rgba(var(--v-theme-warning), .14); color: rgb(var(--v-theme-warning));
  font-size: 13px; font-weight: 500;
}}
#{history_id}:checked ~ .tsc-alert {{ display: flex; }}
{p} .tsc-alert-btn {{
  cursor: pointer; padding: 4px 10px; border-radius: 7px; font-size: 12px; font-weight: 600;
  border: 1px solid rgba(var(--v-theme-warning), .55); color: rgb(var(--v-theme-warning));
  user-select: none;
}}
{p} .tsc-tab-bar {{
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: 8px; margin-bottom: 12px;
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), .12);
}}
{p} .tsc-tabs-nav {{ display: flex; gap: 6px; margin-bottom: -1px; }}
{p} .tsc-tabs-nav label {{
  display: inline-flex; align-items: center; gap: 7px;
  padding: 9px 14px; cursor: pointer; font-size: 13.5px; font-weight: 600;
  border-bottom: 2px solid transparent; color: rgba(var(--v-theme-on-surface), .62);
  user-select: none;
}}
{p} .tsc-dl-filter {{
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px; padding-bottom: 6px;
}}
{p} .tsc-dl-filter-label {{ font-size: 12px; color: rgba(var(--v-theme-on-surface), .52); }}
{p} .tsc-dl-filter label {{
  display: inline-flex; align-items: center; padding: 3px 10px; border-radius: 999px;
  cursor: pointer; font-size: 12px; font-weight: 500;
  border: 1px solid rgba(var(--v-theme-on-surface), .14);
  color: rgba(var(--v-theme-on-surface), .68); user-select: none; transition: all .15s;
}}
{p} .tsc-dl-filter label:hover {{
  border-color: rgba(var(--v-theme-primary), .35); color: rgb(var(--v-theme-primary));
}}
{p} .tsc-filter-empty {{
  display: none; padding: 26px 16px; text-align: center; font-size: 13px;
  color: rgba(var(--v-theme-on-surface), .55);
}}
{p} .tsc-badge {{
  font-size: 11px; padding: 1px 7px; border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), .10); color: rgba(var(--v-theme-on-surface), .70);
}}
{p} .tsc-badge-warn {{ background: rgba(var(--v-theme-warning), .18); color: rgb(var(--v-theme-warning)); }}
#{history_id}:checked ~ .tsc-tab-bar label[for="{history_id}"],
#{pending_id}:checked ~ .tsc-tab-bar label[for="{pending_id}"] {{
  color: rgb(var(--v-theme-primary)); border-bottom-color: rgb(var(--v-theme-primary));
}}
#{history_id}:checked ~ .tsc-tab-bar label[for="{history_id}"] .tsc-badge,
#{pending_id}:checked ~ .tsc-tab-bar label[for="{pending_id}"] .tsc-badge:not(.tsc-badge-warn) {{
  background: rgba(var(--v-theme-primary), .16); color: rgb(var(--v-theme-primary));
}}
#{history_id}:focus-visible ~ .tsc-tab-bar label[for="{history_id}"],
#{pending_id}:focus-visible ~ .tsc-tab-bar label[for="{pending_id}"] {{
  outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: -3px;
}}
#{history_id}:not(:checked) ~ .record-history,
#{pending_id}:not(:checked) ~ .record-pending {{ display: none; }}
{p} .tsc-table {{
  border: 1px solid rgba(var(--v-theme-on-surface), .10); border-radius: 12px;
  overflow: hidden; max-height: 520px; overflow-y: auto;
}}
{p} .tsc-row {{
  display: grid; grid-template-columns: 108px minmax(0, 1fr) 168px; gap: 12px;
  padding: 12px 16px; border-bottom: 1px solid rgba(var(--v-theme-on-surface), .09); align-items: start;
}}
{p} .tsc-row:last-child {{ border-bottom: 0; }}
{p} .tsc-row:not(.tsc-row-head):hover {{ background: rgba(var(--v-theme-on-surface), .03); }}
{p} .tsc-row-head {{
  position: sticky; top: 0; z-index: 2;
  background: rgb(var(--v-theme-surface));
  box-shadow: inset 0 -1px 0 rgba(var(--v-theme-on-surface), .10);
  font-size: 11.5px; font-weight: 700; color: rgba(var(--v-theme-on-surface), .52);
  padding: 9px 16px;
}}
{p} .tsc-right {{ text-align: right; font-size: 12px; color: rgba(var(--v-theme-on-surface), .55); }}
@media (max-width: 720px) {{
  {p} .tsc-row {{ grid-template-columns: 1fr; gap: 6px; }}
  {p} .tsc-row-head {{ display: none; }}
  {p} .tsc-right {{ text-align: left; }}
}}
{p} .tsc-title {{ font-weight: 600; font-size: 13.5px; line-height: 1.4; }}
{p} .tsc-sub {{ font-size: 11.5px; margin-top: 2px; color: rgba(var(--v-theme-on-surface), .52); }}
{p} .tsc-reason {{ font-size: 12px; margin-top: 5px; font-weight: 500; }}
{p} .tsc-details {{ margin-top: 7px; }}
{p} .tsc-details > summary {{
  cursor: pointer; font-size: 12px; font-weight: 500; color: rgb(var(--v-theme-primary));
  list-style: none; display: inline-flex; align-items: center; gap: 4px; user-select: none;
}}
{p} .tsc-details > summary::-webkit-details-marker {{ display: none; }}
{p} .tsc-details > summary::before {{ content: "▸"; display: inline-block; font-size: 11px; transition: transform .15s; }}
{p} .tsc-details[open] > summary::before {{ transform: rotate(90deg); }}
{p} .tsc-detail-box {{
  margin-top: 7px; padding: 10px 12px; border-radius: 9px;
  background: rgba(var(--v-theme-on-surface), .04);
  border: 1px solid rgba(var(--v-theme-on-surface), .09);
  font-size: 12px; display: grid; gap: 5px;
}}
{p} .tsc-detail-kv {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; }}
{p} .tsc-detail-k {{ color: rgba(var(--v-theme-on-surface), .52); min-width: 68px; font-weight: 600; }}
{p} .tsc-detail-files {{
  margin-top: 4px; padding-top: 6px; border-top: 1px dashed rgba(var(--v-theme-on-surface), .12);
  display: grid; gap: 3px; max-height: 150px; overflow-y: auto;
}}
{p} .tsc-empty {{
  padding: 32px 16px; text-align: center; border-radius: 12px; font-size: 13px;
  color: rgba(var(--v-theme-on-surface), .55);
  border: 1px dashed rgba(var(--v-theme-on-surface), .18);
}}{dl_rules}"""

    def _header_bar(self, *, running: bool, can_run: bool, last_run: dict) -> dict:
        """Render the top status chips bar and the manual execution trigger."""
        if not self._enabled:
            state_cls, state_text = "tsc-chip", "已停用"
        elif self._dry_run:
            state_cls, state_text = "tsc-chip tsc-chip-primary", "运行中 · 预览模式"
        else:
            state_cls, state_text = "tsc-chip tsc-chip-success", "运行中 · 自动清理"

        chips = [
            {"component": "span", "props": {"class": state_cls}, "content": [
                {"component": "span", "props": {"class": "tsc-dot"}},
                {"component": "span", "text": state_text},
            ]},
            {"component": "span", "props": {"class": "tsc-chip"},
             "text": f"每 {self._interval_minutes} 分钟巡检"},
            {"component": "span",
             "props": {"class": "tsc-chip tsc-chip-info" if self._downloaders else "tsc-chip tsc-chip-warning"},
             "text": "下载器：" + ("、".join(sorted(self._downloaders)) or "未选择")},
        ]
        if self._allow_missing_targets:
            chips.append({"component": "span", "props": {"class": "tsc-chip"}, "text": "允许目标缺失"})

        status_hint = "正在检查待处理种子…" if running else (
            f"最近检查：{last_run.get('time')}" if last_run.get("time") else "尚未执行检查"
        )
        return {
            "component": "div",
            "props": {"class": "tsc-header"},
            "content": [
                {"component": "div", "props": {"class": "tsc-chips"}, "content": chips},
                {"component": "div", "props": {"class": "tsc-actions"}, "content": [
                    {"component": "span", "props": {"class": "tsc-subtle", "style": "font-size: 12px;"},
                     "text": status_hint},
                    {
                        "component": "VBtn",
                        "props": {"color": "primary", "variant": "flat", "size": "small", "disabled": not can_run},
                        "text": "立即执行",
                        "events": {"click": {
                            "api": f"plugin/{self.__class__.__name__}/run_now",
                            "method": "post",
                            "params": {},
                        }},
                    },
                ]},
            ],
        }

    @staticmethod
    def _kpi_cards(*, pending: List[dict], history: List[dict], last_run: dict) -> dict:
        """Render the 4-card KPI summary row."""
        pending_count = len(pending)
        deleted_last = int(last_run.get("deleted", 0) or 0)
        checked_last = int(last_run.get("checked", 0) or 0)
        ready_last = int(last_run.get("ready", 0) or 0)
        removed_last = int(last_run.get("removed", 0) or 0)
        total_deleted = sum(1 for item in history if item.get("action") != "removed")
        last_msg = last_run.get("message") or "等待首次巡检"

        def card(label: str, value: str, sub: str, color_cls: str = "") -> dict:
            num_cls = f"tsc-kpi-num {color_cls}".strip()
            return {
                "component": "div",
                "props": {"class": "tsc-kpi"},
                "content": [
                    {"component": "span", "props": {"class": "tsc-kpi-label"}, "text": label},
                    {"component": "span", "props": {"class": num_cls}, "text": value},
                    {"component": "span", "props": {"class": "tsc-kpi-sub tsc-wrap"}, "text": sub},
                ],
            }

        return {
            "component": "div",
            "props": {"class": "tsc-kpis"},
            "content": [
                card(
                    "当前待处理",
                    str(pending_count),
                    "存在未整理或被拦截项" if pending_count else "全部清空，状态健康",
                    "tsc-c-warning" if pending_count else "tsc-c-success",
                ),
                card(
                    "上次清理",
                    str(deleted_last),
                    f"{last_msg} · 检查 {checked_last} 个" if last_run else last_msg,
                    "tsc-c-success",
                ),
                card(
                    "预览可清 / 移出",
                    f"{ready_last} / {removed_last}",
                    "仅预览命中 / 已消失移出",
                    "tsc-c-info",
                ),
                card(
                    "近 100 条累计清理",
                    str(total_deleted),
                    f"记录共 {len(history)} 条",
                ),
            ],
        }

    def _record_tabs(
        self, group: str, history_id: str, pending_id: str,
        history: List[dict], pending: List[dict],
        filter_downloaders: List[str] = (),
    ) -> dict:
        """Render pure-CSS radio tabs with optional downloader filter and pending shortcut."""
        dl_index = {dl: idx for idx, dl in enumerate(filter_downloaders)}
        content: List[dict] = [
            {"component": "input", "props": {
                "type": "radio", "name": group, "id": history_id, "value": "history",
                "checked": True, "aria-controls": f"{history_id}-panel",
            }},
            {"component": "input", "props": {
                "type": "radio", "name": group, "id": pending_id, "value": "pending",
                "aria-controls": f"{pending_id}-panel",
            }},
        ]
        if filter_downloaders:
            dl_group = f"{group}-dl"
            content.append({"component": "input", "props": {
                "type": "radio", "name": dl_group, "id": f"{group}-dl-all",
                "value": "all", "checked": True,
            }})
            for idx, dl in enumerate(filter_downloaders):
                content.append({"component": "input", "props": {
                    "type": "radio", "name": dl_group, "id": f"{group}-dl-{idx}",
                    "value": dl,
                }})
        if pending:
            content.append({
                "component": "div",
                "props": {"class": "tsc-alert"},
                "content": [
                    {"component": "span",
                     "text": f"当前有 {len(pending)} 个待处理种子暂未清理（未整理完成或已跳过），建议检查"},
                    {"component": "label", "props": {"for": pending_id, "class": "tsc-alert-btn"},
                     "text": "查看待处理 →"},
                ],
            })
        pending_badge_cls = "tsc-badge tsc-badge-warn" if pending else "tsc-badge"
        tab_bar_content: List[dict] = [
            {"component": "div", "props": {"class": "tsc-tabs-nav"}, "content": [
                {"component": "label", "props": {"for": history_id, "id": f"{history_id}-label"}, "content": [
                    {"component": "span", "text": "清理记录"},
                    {"component": "span", "props": {"class": "tsc-badge"}, "text": str(len(history))},
                ]},
                {"component": "label", "props": {"for": pending_id, "id": f"{pending_id}-label"}, "content": [
                    {"component": "span", "text": "待处理"},
                    {"component": "span", "props": {"class": pending_badge_cls}, "text": str(len(pending))},
                ]},
            ]},
        ]
        if filter_downloaders:
            filter_items: List[dict] = [
                {"component": "span", "props": {"class": "tsc-dl-filter-label"}, "text": "下载器"},
                {"component": "label", "props": {"for": f"{group}-dl-all"}, "text": "全部"},
            ]
            for idx, dl in enumerate(filter_downloaders):
                filter_items.append({
                    "component": "label", "props": {"for": f"{group}-dl-{idx}"}, "text": dl,
                })
            tab_bar_content.append({
                "component": "div",
                "props": {"class": "tsc-dl-filter", "role": "group", "aria-label": "按下载器筛选"},
                "content": filter_items,
            })
        content.extend([
            {"component": "div", "props": {"class": "tsc-tab-bar"}, "content": tab_bar_content},
            {"component": "div", "props": {
                "class": "record-history", "id": f"{history_id}-panel", "role": "region",
                "aria-labelledby": f"{history_id}-label",
            }, "content": [self._record_table(history, deleted=True, dl_index=dl_index)]},
            {"component": "div", "props": {
                "class": "record-pending", "id": f"{pending_id}-panel", "role": "region",
                "aria-labelledby": f"{pending_id}-label",
            }, "content": [self._record_table(pending, deleted=False, dl_index=dl_index)]},
        ])
        return {
            "component": "div",
            "props": {"class": "tsc-tabs-wrap", "role": "group", "aria-label": "清理记录与待处理"},
            "content": content,
        }

    def _record_table(
        self, items: List[dict], deleted: bool = False, dl_index: Optional[Dict[str, int]] = None
    ) -> dict:
        """Render the 3-column compact ops table."""
        if not items:
            return {
                "component": "div",
                "props": {"class": "tsc-empty"},
                "text": "暂无清理记录" if deleted else "暂无待处理种子，所有已整理任务均已清理完毕",
            }
        dl_index = dl_index or {}
        rows: List[dict] = [{
            "component": "div",
            "props": {"class": "tsc-row tsc-row-head"},
            "content": [
                {"component": "div", "text": "状态"},
                {"component": "div", "text": "媒体 / 种子信息"},
                {"component": "div", "props": {"style": "text-align: right;"}, "text": "时间与下载器"},
            ],
        }]
        present_downloaders = set()
        for item in items:
            dl = str(item.get("downloader") or "").strip()
            if dl:
                present_downloaders.add(dl)
            rows.append(self._record_row(item, deleted, dl_index.get(dl)))
        if dl_index:
            for dl, idx in dl_index.items():
                if dl not in present_downloaders:
                    rows.append({
                        "component": "div",
                        "props": {"class": f"tsc-filter-empty tsc-empty-dl-{idx}"},
                        "text": f"「{dl}」暂无清理记录" if deleted else f"「{dl}」暂无待处理种子",
                    })
        return {"component": "div", "props": {"class": "tsc-table"}, "content": rows}

    @staticmethod
    def _display_title(item: dict) -> str:
        """Prefer the human-readable organized Chinese title over raw torrent release names."""
        names = item.get("organized_names") or []
        if not names:
            return item.get("name") or "名称暂不可用"
        first = str(names[0])
        stem = PurePosixPath(first).stem or first
        if len(names) == 1:
            return stem
        show = first.split(" - ")[0].strip() or stem
        return f"{show}（共 {len(names)} 个已整理文件）"

    def _status_badge(self, item: dict, deleted: bool) -> Tuple[str, str, str]:
        """Return (label, chip_class, reason_color_class) for a row."""
        if deleted:
            if item.get("action") == "removed":
                return "已移出", "tsc-chip tsc-chip-sm tsc-chip-info", ""
            return "已清理", "tsc-chip tsc-chip-sm tsc-chip-success", ""
        status = self._pending_status(item)
        if status == "未整理完成":
            return status, "tsc-chip tsc-chip-sm tsc-chip-warning", "tsc-c-warning"
        if status == "已跳过":
            return status, "tsc-chip tsc-chip-sm tsc-chip-error", "tsc-c-error"
        if status == "可清理（预览）":
            return status, "tsc-chip tsc-chip-sm tsc-chip-primary", "tsc-c-primary"
        return status, "tsc-chip tsc-chip-sm", "tsc-muted"

    def _record_row(self, item: dict, deleted: bool, dl_idx: Optional[int] = None) -> dict:
        """Render one 3-column ops row with expandable details."""
        names = item.get("organized_names") or []
        ignored = item.get("ignored_missing_targets") or []
        torrent_name = item.get("name") or "名称暂不可用"
        title = self._display_title(item)
        status_text, chip_cls, reason_color = self._status_badge(item, deleted)
        timestamp = item.get("time") if deleted else self._format_time(float(item["last_event"]))

        mid_content: List[dict] = [
            {"component": "div", "props": {"class": "tsc-title tsc-wrap"}, "text": title},
            {"component": "div", "props": {"class": "tsc-sub tsc-mono tsc-wrap"},
             "text": torrent_name if names else "暂无成功整理名称"},
        ]
        if not deleted:
            status = self._pending_status(item)
            if status in ("未整理完成", "已跳过") or (
                status == "可清理（预览）" and item.get("reason") and item.get("reason") != "预览：符合删除条件"
            ):
                mid_content.append({
                    "component": "div",
                    "props": {"class": f"tsc-reason tsc-wrap {reason_color}".strip()},
                    "text": item.get("reason") or "等待检查结果",
                })
        elif ignored:
            mid_content.append({
                "component": "div",
                "props": {"style": "margin-top: 5px;"},
                "content": [{
                    "component": "span",
                    "props": {"class": "tsc-chip tsc-chip-sm"},
                    "text": f"忽略 {len(ignored)} 个缺失目标",
                }],
            })

        detail_rows: List[dict] = [
            {"component": "div", "props": {"class": "tsc-detail-kv"}, "content": [
                {"component": "span", "props": {"class": "tsc-detail-k"}, "text": "种子名称"},
                {"component": "span", "props": {"class": "tsc-mono tsc-wrap"}, "text": torrent_name},
            ]},
            {"component": "div", "props": {"class": "tsc-detail-kv"}, "content": [
                {"component": "span", "props": {"class": "tsc-detail-k"}, "text": "Hash"},
                {"component": "span", "props": {"class": "tsc-mono tsc-wrap"}, "text": item["hash"]},
            ]},
        ]
        if deleted:
            detail_rows.append({"component": "div", "props": {"class": "tsc-detail-kv"}, "content": [
                {"component": "span", "props": {"class": "tsc-detail-k"}, "text": "处理结果"},
                {"component": "span", "props": {"class": "tsc-wrap"},
                 "text": item.get("message") or "已删除下载器任务及下载文件"},
            ]})
        if ignored:
            detail_rows.append({"component": "div", "props": {"class": "tsc-detail-files"}, "content": [
                {"component": "div", "props": {"class": "tsc-detail-k"},
                 "text": f"已忽略缺失目标（{len(ignored)}）"},
                *[{"component": "div", "props": {"class": "tsc-mono tsc-muted tsc-wrap"},
                   "text": f"• {path}"} for path in ignored],
            ]})
        if names:
            detail_rows.append({"component": "div", "props": {"class": "tsc-detail-files"}, "content": [
                {"component": "div", "props": {"class": "tsc-detail-k"},
                 "text": f"已整理文件（{len(names)}）"},
                *[{"component": "div", "props": {"class": "tsc-muted tsc-wrap"},
                   "text": f"• {name}"} for name in names],
            ]})

        summary_text = f"查看详情（{len(names)} 个文件）" if len(names) > 1 else "查看详情"
        mid_content.append({
            "component": "details",
            "props": {"class": "tsc-details"},
            "content": [
                {"component": "summary", "text": summary_text},
                {"component": "div", "props": {"class": "tsc-detail-box"}, "content": detail_rows},
            ],
        })

        row_cls = f"tsc-row tsc-dl-{dl_idx}" if dl_idx is not None else "tsc-row"
        return {
            "component": "div",
            "props": {"class": row_cls},
            "content": [
                {"component": "div", "content": [
                    {"component": "span", "props": {"class": chip_cls}, "text": status_text},
                ]},
                {"component": "div", "props": {"style": "min-width: 0;"}, "content": mid_content},
                {"component": "div", "props": {"class": "tsc-right"}, "content": [
                    {"component": "div", "text": timestamp},
                    {"component": "div", "props": {"style": "margin-top: 3px;"}, "text": item["downloader"]},
                ]},
            ],
        }

    @staticmethod
    def _format_time(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")

    def _pending_status(self, item: dict) -> str:
        """Translate current and legacy decisions into short user-facing states."""
        if not self._enabled:
            return "已暂停"
        if item["downloader"] not in self._downloaders:
            return "下载器未选中"
        reason = item.get("reason")
        if not reason or reason in self._waiting_reasons or reason == "该下载器未选中，保留任务":
            return "待检查"
        if reason.startswith("预览：符合删除条件"):
            return "可清理（预览）"
        if reason in ("仍有文件没有整理记录", "最新整理记录失败"):
            return "未整理完成"
        return "已跳过"

    @staticmethod
    def _history_name(item: dict) -> str:
        """Look up display metadata locally without treating it as safety evidence."""
        try:
            history = DownloadHistoryOper().get_by_hash(item["hash"])
            if getattr(history, "downloader", None) == item["downloader"]:
                name = getattr(history, "torrent_name", None)
                return name.strip() if isinstance(name, str) else ""
        except Exception as error:
            logger.debug(f"整理后清理做种：暂时无法读取种子名称：{error}")
        return ""

    @staticmethod
    def _history_organized_names(item: dict):
        """Use the latest successful destination per source as display metadata."""
        try:
            histories = TransferHistoryOper().list_by_hash(item["hash"]) or []
            latest = {}
            for history in histories:
                recorded_dl = getattr(history, "downloader", None)
                if recorded_dl and recorded_dl != item["downloader"]:
                    continue
                recorded_hash = getattr(history, "download_hash", None)
                if recorded_hash and str(recorded_hash).lower() != item["hash"].lower():
                    continue
                source = getattr(history, "src", None)
                if not source:
                    continue
                previous = latest.get(source)
                if previous is None or int(getattr(history, "id", 0) or 0) > int(getattr(previous, "id", 0) or 0):
                    latest[source] = history
            extensions = {str(ext).lower() for ext in settings.RMT_MEDIAEXT}
            destinations = set()
            for history in latest.values():
                destination = getattr(history, "dest", None)
                if getattr(history, "status", False) and isinstance(destination, str) and destination:
                    path = PurePosixPath(destination.replace("\\", "/"))
                    if path.suffix.lower() in extensions:
                        destinations.add(str(path))
            return [PurePosixPath(path).name for path in sorted(destinations)]
        except Exception as error:
            logger.debug(f"整理后清理做种：暂时无法读取整理后名称：{error}")
            return None

    def _refresh_pending_metadata(self, item: dict, torrents: List[Any] = None):
        """Merge display names without changing the event generation used for deletion."""
        torrent = self._matching_torrent(torrents, item) if torrents is not None else None
        # DownloaderTorrent.title is the original release name; .name is parsed media metadata.
        title = getattr(torrent, "title", None)
        name = title.strip() if isinstance(title, str) else ""
        name = name or item.get("name") or self._history_name(item)
        organized_names = self._history_organized_names(item)
        updates = {}
        if name:
            updates["name"] = name
        if organized_names is not None:
            updates["organized_names"] = organized_names
        with self._pending_lock:
            pending = self._load_pending()
            for current in pending:
                if (current["downloader"] == item["downloader"]
                        and current["hash"].lower() == item["hash"].lower()):
                    if current.get("last_event") != item.get("last_event"):
                        return
                    if any(current.get(key) != value for key, value in updates.items()):
                        current.update(updates)
                        self.save_data("pending", pending)
                    break
            item.update(updates)

    @staticmethod
    def _task_label(item: dict) -> str:
        return f"{item.get('name') or '名称暂不可用'}（{item['downloader']} / {item['hash']}）"

    def stop_service(self):
        """MoviePilot owns the interval service; no private thread remains."""
        pass

    def _load_pending(self) -> List[dict]:
        """Read valid queued torrent identities from plugin-owned storage."""
        data = self.get_data("pending") or []
        if not isinstance(data, list):
            return []
        pending = []
        for item in data:
            if not isinstance(item, dict) or not item.get("downloader") or not item.get("hash"):
                continue
            try:
                float(item.get("last_event"))
            except (TypeError, ValueError):
                continue
            pending.append(item)
        return pending

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event):
        """Remember the torrent; deleting in a per-file event would be premature."""
        if not self._enabled:
            return
        data = event.event_data
        if not data:
            return
        transferinfo = _value(data, "transferinfo")
        if not transferinfo or not _value(transferinfo, "success", False):
            return
        downloader = str(_value(data, "downloader") or "").strip()
        download_hash = str(_value(data, "download_hash") or "").strip()
        if not downloader or downloader not in self._downloaders or not download_hash:
            return
        identity = {"downloader": downloader, "hash": download_hash}
        name = self._history_name(identity)
        organized_names = self._history_organized_names(identity)
        with self._pending_lock:
            pending = self._load_pending()
            current = next((item for item in pending if item["downloader"] == downloader
                            and item["hash"].lower() == download_hash.lower()), None)
            if current:
                current["last_event"] = time.time()
                current["reason"] = self._waiting_reason
                if name and not current.get("name"):
                    current["name"] = name
                if organized_names is not None:
                    current["organized_names"] = organized_names
            else:
                pending.append({
                    "downloader": downloader,
                    "hash": download_hash,
                    "name": name,
                    "organized_names": organized_names or [],
                    "last_event": time.time(),
                    "reason": self._waiting_reason,
                })
            self.save_data("pending", pending)

    def _set_reason(self, item: dict, reason: str):
        """Update a pending item's reason without losing a newer transfer event."""
        with self._pending_lock:
            pending = self._load_pending()
            for current in pending:
                if (current["downloader"] == item["downloader"]
                        and current["hash"].lower() == item["hash"].lower()):
                    if current.get("last_event") == item.get("last_event"):
                        if current.get("reason") != reason:
                            current["reason"] = reason
                            self.save_data("pending", pending)
                            logger.info(f"整理后清理做种 {self._task_label(current)}：{reason}")
                    return
            if item.get("_discovered"):
                entry = {
                    "downloader": item["downloader"],
                    "hash": item["hash"],
                    "name": item.get("name") or "",
                    "organized_names": list(item.get("organized_names") or []),
                    "last_event": item["last_event"],
                    "reason": reason,
                }
                pending.append(entry)
                self.save_data("pending", pending)
                logger.info(f"整理后清理做种 {self._task_label(entry)}：{reason}")

    def _record_deleted(self, item: dict, missing_targets=()):
        """Remove finished work and retain a short audit trail."""
        with self._pending_lock:
            pending = [
                current for current in self._load_pending()
                if not (current["downloader"] == item["downloader"]
                        and current["hash"].lower() == item["hash"].lower())
            ]
            self.save_data("pending", pending)
            history = self.get_data("history") or []
            history.append({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "downloader": item["downloader"],
                "hash": item["hash"],
                "name": item.get("name") or "",
                "organized_names": list(item.get("organized_names") or []),
                "action": "deleted",
                "message": "已删除下载器任务及下载文件" + (
                    f"；按设置忽略 {len(missing_targets)} 个缺失整理目标" if missing_targets else ""
                ),
                "ignored_missing_targets": list(missing_targets),
            })
            self.save_data("history", history[-100:])

    def _remove_missing_pending(self, item: dict) -> bool:
        """Retire a confirmed absent task without removing downloader data."""
        with self._pending_lock:
            if not self._enabled or item["downloader"] not in self._downloaders:
                return False
            pending = self._load_pending()
            matches = [current for current in pending
                       if current["downloader"] == item["downloader"]
                       and current["hash"].lower() == item["hash"].lower()]
            if len(matches) != 1 or matches[0].get("last_event") != item.get("last_event"):
                return False
            current = matches[0]
            pending.remove(current)
            self.save_data("pending", pending)
            history = self.get_data("history") or []
            message = "下载器任务已不存在，已移出待处理（未删除文件）"
            history.append({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "downloader": current["downloader"],
                "hash": current["hash"],
                "name": current.get("name") or "",
                "organized_names": list(current.get("organized_names") or []),
                "action": "removed",
                "message": message,
            })
            self.save_data("history", history[-100:])
            logger.info(f"整理后清理做种 {self._task_label(current)}：{message}")
            return True

    @staticmethod
    def _torrent_present(torrents: List[Any], item: dict) -> bool:
        """Treat even duplicate matching tasks as present, never as absent."""
        return any(getattr(torrent, "downloader", None) == item["downloader"]
                   and str(getattr(torrent, "hash", "")).lower() == item["hash"].lower()
                   for torrent in torrents)

    @staticmethod
    def _matching_torrent(torrents: List[Any], item: dict):
        """Require exactly one live task with the queued downloader and hash."""
        matches = [
            torrent for torrent in torrents
            if getattr(torrent, "downloader", None) == item["downloader"]
            and str(getattr(torrent, "hash", "")).lower() == item["hash"].lower()
        ]
        return matches[0] if len(matches) == 1 else None

    def _inventory_hashes(self):
        """Get a successful raw snapshot from every enabled configured downloader."""
        helper = DownloaderHelper()
        configs = helper.get_configs()
        services = helper.get_services()
        if not configs:
            return None
        identities = set()
        service_types = {}
        enabled_names = [
            name for name, cfg in configs.items()
            if getattr(cfg, "enabled", True) is not False
        ]
        if not enabled_names:
            return None
        for name in enabled_names:
            service = services.get(name)
            if not service or service.instance.is_inactive():
                logger.warning(f"整理后清理做种：下载器 {name} 不可用，本轮不删除")
                return None
            try:
                torrents, error = service.instance.get_torrents()
            except Exception as exc:
                logger.warning(f"整理后清理做种：下载器 {name} 查询失败，本轮不删除：{exc}")
                return None
            if error or torrents is None:
                logger.warning(f"整理后清理做种：下载器 {name} 查询失败，本轮不删除")
                return None
            service_types[name] = service.type
            for torrent in torrents:
                raw_hash = (torrent.get("hash") if isinstance(torrent, dict)
                            else getattr(torrent, "hashString", None) or getattr(torrent, "hash", None))
                if not raw_hash:
                    logger.warning(f"整理后清理做种：下载器 {name} 返回无 Hash 任务，本轮不删除")
                    return None
                identities.add((name, str(raw_hash).lower()))
        return identities, service_types

    def _snapshot_torrents(self):
        """Require the downloader and MoviePilot views to agree before use."""
        snapshot = self._inventory_hashes()
        if snapshot is None:
            return None
        inventory, service_types = snapshot
        all_torrents = self.chain.list_torrents(include_all_tags=True)
        if all_torrents is None:
            logger.warning("整理后清理做种：查询下载器任务失败，本轮不删除")
            return None
        normalized = {
            (getattr(torrent, "downloader", None), str(getattr(torrent, "hash", "")).lower())
            for torrent in all_torrents
        }
        if inventory != normalized:
            logger.warning("整理后清理做种：下载器任务快照不一致，本轮不删除")
            return None
        return all_torrents, service_types

    @staticmethod
    def _lookup_transfer_by_src(transfer_oper: Any, source: str) -> List[Any]:
        """Look up transfer records by source path across V2 and V3 oper APIs."""
        records: List[Any] = []
        if hasattr(transfer_oper, "get_by_src"):
            try:
                record = transfer_oper.get_by_src(source)
                if record is not None:
                    records.append(record)
            except Exception as error:
                logger.debug(f"整理后清理做种：按源路径查询整理记录失败（{source}）：{error}")
        if hasattr(transfer_oper, "list_success_by_src"):
            try:
                extra = transfer_oper.list_success_by_src(source) or []
                records.extend(extra)
            except Exception as error:
                logger.debug(f"整理后清理做种：按源路径查询成功整理记录失败（{source}）：{error}")
        return records

    def _get_torrent_files(self, download_hash: str, downloader: str):
        torrent_files = self.chain.torrent_files(tid=download_hash, downloader=downloader)
        if torrent_files is not None and not isinstance(torrent_files, list):
            torrent_files = getattr(torrent_files, "data", None)
        return torrent_files

    @staticmethod
    def _torrent_is_completed(torrent: Any) -> bool:
        selected_completed = _value(torrent, "selected_completed")
        if selected_completed is False:
            return False
        if selected_completed is True:
            return True
        raw_progress = _value(torrent, "progress")
        if isinstance(raw_progress, bool):
            return False
        try:
            progress = float(raw_progress if raw_progress is not None else 0)
        except (TypeError, ValueError):
            return False
        return not math.isnan(progress) and progress >= 100

    def _discover_organized_candidates(
        self,
        all_torrents: List[Any],
        service_types: Dict[str, str],
        existing_keys: set,
        deleted_keys: set,
        transfer_oper: Any,
    ) -> List[dict]:
        """Discover completed torrents that already have MoviePilot transfer records.

        Uses database lookups only so unrelated seeding torrents do not trigger
        extra downloader file-list requests.
        """
        discovered: List[dict] = []
        media_exts = {str(ext).lower() for ext in settings.RMT_MEDIAEXT}
        for torrent in all_torrents:
            dl = getattr(torrent, "downloader", None)
            raw_hash = str(getattr(torrent, "hash", "") or "").strip()
            if not dl or not raw_hash or dl not in self._downloaders:
                continue
            if service_types.get(dl) not in ("qbittorrent", "transmission"):
                continue
            key = (dl, raw_hash.lower())
            if key in existing_keys or key in deleted_keys:
                continue
            if not self._torrent_is_completed(torrent):
                continue

            matched_records: List[Any] = []
            try:
                by_hash = transfer_oper.list_by_hash(raw_hash) or []
            except Exception:
                by_hash = []
            for rec in by_hash:
                if not _value(rec, "status", False):
                    continue
                rec_dl = _value(rec, "downloader")
                if rec_dl and rec_dl != dl:
                    continue
                rec_hash = _value(rec, "download_hash")
                if not rec_hash or str(rec_hash).lower() != raw_hash.lower():
                    continue
                matched_records.append(rec)

            if not matched_records:
                content_path = _path(_value(torrent, "content_path") or _value(torrent, "path"))
                if content_path:
                    src_records: List[Any] = []
                    if hasattr(transfer_oper, "list_success_by_src"):
                        try:
                            src_records.extend(
                                transfer_oper.list_success_by_src(content_path, recursive=True) or []
                            )
                        except TypeError:
                            try:
                                src_records.extend(transfer_oper.list_success_by_src(content_path) or [])
                            except Exception:
                                pass
                        except Exception:
                            pass
                    if not src_records and hasattr(transfer_oper, "get_by_src"):
                        try:
                            rec = transfer_oper.get_by_src(content_path)
                            if rec is not None:
                                src_records.append(rec)
                        except Exception:
                            pass
                    for rec in src_records:
                        if not _value(rec, "status", False):
                            continue
                        rec_dl = _value(rec, "downloader")
                        if rec_dl and rec_dl != dl:
                            continue
                        rec_hash = _value(rec, "download_hash")
                        if rec_hash and str(rec_hash).lower() != raw_hash.lower():
                            continue
                        matched_records.append(rec)

            if not matched_records:
                continue

            dests = {
                str(PurePosixPath(str(_value(h, "dest")).replace("\\", "/")))
                for h in matched_records
                if isinstance(_value(h, "dest"), str) and _value(h, "dest")
                and PurePosixPath(str(_value(h, "dest")).replace("\\", "/")).suffix.lower() in media_exts
            }
            organized_names = [PurePosixPath(p).name for p in sorted(dests)]
            title = getattr(torrent, "title", None)
            name = title.strip() if isinstance(title, str) else ""
            discovered.append({
                "downloader": dl,
                "hash": raw_hash,
                "name": name or self._history_name({"downloader": dl, "hash": raw_hash}),
                "organized_names": organized_names,
                "last_event": time.time(),
                "reason": self._waiting_reason,
                "_discovered": True,
            })
            existing_keys.add(key)
        return discovered

    def _inspect_pending(self, item, all_torrents, download_oper, transfer_oper):
        """Re-read file and history evidence for one queued or discovered torrent."""
        torrent = self._matching_torrent(all_torrents, item)
        torrent_files = self._get_torrent_files(item["hash"], item["downloader"]) if torrent else None
        return inspect_candidate(
            download_hash=item["hash"],
            downloader=item["downloader"],
            torrent=torrent,
            all_torrents=all_torrents,
            torrent_files=torrent_files,
            download_history=download_oper.get_by_hash(item["hash"]),
            download_files=download_oper.get_files_by_hash(item["hash"]),
            transfer_histories=transfer_oper.list_by_hash(item["hash"]),
            media_extensions=settings.RMT_MEDIAEXT,
            torrent_file_lookup=self.chain.torrent_files,
            transfer_history_lookup=lambda src: self._lookup_transfer_by_src(transfer_oper, src),
            allow_missing_targets=self._allow_missing_targets,
        )

    def scan_pending(self) -> dict:
        """Reconcile queued and completed organized torrents before cleanup."""
        result = {"success": True, "message": "检查完成", "checked": 0,
                  "deleted": 0, "removed": 0, "ready": 0, "retained": 0}
        if not self._enabled:
            return dict(result, success=False, message="请先启用插件")
        if not self._downloaders:
            return dict(result, success=False, message="请先选择允许清理的下载器")
        if not self._scan_lock.acquire(blocking=False):
            return dict(result, success=False, message="正在检查中，请稍后查看结果")
        preview = self._dry_run
        try:
            with self._pending_lock:
                # Preserve this scan's event generation even if storage returns shared dicts.
                pending = [dict(item) for item in self._load_pending()]
            result["retained"] = len(pending)
            selected_pending = []
            for item in pending:
                if item["downloader"] in self._downloaders:
                    selected_pending.append(item)
                else:
                    self._set_reason(item, "该下载器未选中，保留任务")
            snapshot = self._snapshot_torrents()
            if snapshot is None:
                if not selected_pending:
                    result["message"] = "暂无待处理种子" if not pending else "所选下载器暂无待处理种子"
                    return result
                result.update(success=False, message="无法核对下载器任务，本轮未执行清理")
                return result
            all_torrents, service_types = snapshot
            download_oper = DownloadHistoryOper()
            transfer_oper = TransferHistoryOper()

            existing_keys = {
                (item["downloader"], item["hash"].lower()) for item in pending
            }
            deleted_keys = {
                (entry.get("downloader"), str(entry.get("hash", "")).lower())
                for entry in (self.get_data("history") or [])
                if isinstance(entry, dict) and entry.get("action") == "deleted" and entry.get("hash")
            }
            discovered = self._discover_organized_candidates(
                all_torrents, service_types, existing_keys, deleted_keys, transfer_oper
            )
            candidates = selected_pending + discovered
            result["retained"] += len(discovered)

            if not candidates:
                result["message"] = "暂无待处理种子" if not pending else "所选下载器暂无待处理种子"
                return result

            for item in candidates:
                result["checked"] += 1
                self._refresh_pending_metadata(item, all_torrents)
                if service_types.get(item["downloader"]) not in ("qbittorrent", "transmission"):
                    self._set_reason(item, "仅支持 qBittorrent 和 Transmission 下载任务")
                    continue
                try:
                    if not self._torrent_present(all_torrents, item):
                        # Confirm absence using another successful inventory, not a failed lookup.
                        confirmed = self._snapshot_torrents()
                        if confirmed is None:
                            self._set_reason(item, "无法确认下载器任务已移除，保留待处理")
                            continue
                        confirmed_torrents, confirmed_types = confirmed
                        if confirmed_types.get(item["downloader"]) not in ("qbittorrent", "transmission"):
                            self._set_reason(item, "下载器不可用或类型变化，保留待处理")
                            continue
                        if self._torrent_present(confirmed_torrents, item):
                            self._set_reason(item, "下载器任务重新出现，等待下次复核")
                            continue
                        if self._remove_missing_pending(item):
                            result["removed"] += 1
                            result["retained"] -= 1
                        continue
                    inspection = self._inspect_pending(item, all_torrents, download_oper, transfer_oper)
                    if not inspection.ready:
                        self._set_reason(item, inspection.reason)
                        continue
                    if preview or self._dry_run:
                        result["ready"] += 1
                        self._set_reason(item, "预览：符合删除条件" + (
                            f"；{inspection.reason}" if inspection.missing_targets else ""
                        ))
                        continue
                    # Recheck live tasks and files immediately before the destructive call.
                    # Another torrent may have started using this data during the scan.
                    fresh_snapshot = self._snapshot_torrents()
                    if fresh_snapshot is None:
                        self._set_reason(item, "删除前无法重新核对下载器任务")
                        continue
                    fresh_torrents, fresh_types = fresh_snapshot
                    if fresh_types.get(item["downloader"]) not in ("qbittorrent", "transmission"):
                        self._set_reason(item, "下载器类型发生变化")
                        continue
                    fresh_result = self._inspect_pending(
                        item, fresh_torrents, download_oper, transfer_oper
                    )
                    if not fresh_result.ready:
                        self._set_reason(item, fresh_result.reason)
                        continue
                    # A later transfer event invalidates this scan's evidence.
                    with self._pending_lock:
                        current = next((entry for entry in self._load_pending()
                                        if entry["downloader"] == item["downloader"]
                                        and entry["hash"].lower() == item["hash"].lower()), None)
                        if not item.get("_discovered"):
                            if not current or current.get("last_event") != item.get("last_event"):
                                continue
                        elif current is not None:
                            # A transfer event arrived while we were inspecting this discovered torrent.
                            continue
                        if item["downloader"] not in self._downloaders:
                            self._set_reason(item, "该下载器未选中，保留任务")
                            continue
                        if not self._enabled:
                            self._set_reason(item, "插件已停用，保留任务")
                            result.update(success=False, message="插件已停用，本轮检查已停止")
                            break
                        if preview or self._dry_run:
                            result["ready"] += 1
                            self._set_reason(item, "预览：符合删除条件" + (
                                f"；{fresh_result.reason}" if fresh_result.missing_targets else ""
                            ))
                            continue
                        if fresh_result.missing_targets and not self._allow_missing_targets:
                            self._set_reason(item, "允许整理目标缺失时清理已关闭，保留任务")
                            continue
                        if self.chain.remove_torrents(
                            hashs=item["hash"], delete_file=True, downloader=item["downloader"]
                        ):
                            result["deleted"] += 1
                            result["retained"] -= 1
                            self._record_deleted(item, missing_targets=fresh_result.missing_targets)
                            logger.info(f"整理后清理做种：已删除 {self._task_label(item)} 及下载文件" + (
                                f"；{fresh_result.reason}" if fresh_result.missing_targets else ""
                            ))
                        else:
                            self._set_reason(item, "下载器删除失败，等待下次重试")
                except Exception as error:
                    result.update(success=False, message="检查结束，部分任务复核异常")
                    logger.error(f"整理后清理做种：复核 {self._task_label(item)} 失败：{error}")
                    self._set_reason(item, "复核异常，等待下次重试")
            return result
        except Exception as error:
            logger.error(f"整理后清理做种：本轮检查异常：{error}")
            result.update(success=False, message="本轮检查异常，未完成的任务已保留")
            return result
        finally:
            result["time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                self.save_data("last_run", dict(result))
            except Exception as error:
                logger.error(f"整理后清理做种：保存本次执行结果失败：{error}")
            finally:
                self._scan_lock.release()
