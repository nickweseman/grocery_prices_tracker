"""Windows Task Scheduler install/remove for the daily price check and the web app (Phase 5).

Tasks are registered from task XML (`schtasks /Create /XML`) rather than schtasks flags, because
only the XML can say: run on battery too, no 72-hour time limit for the web app, and a missed
6:00 AM run (computer asleep or off) starts as soon as it can. Both tasks run only while the user
is logged on (a headed browser needs the desktop; a locked screen is fine) and start
`pythonw.exe`, so no console window opens; their output goes to data/logs/task-<command>.out.
"""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

from arbiter.config import DATA_DIR, PROJECT_ROOT, Settings

PRICE_CHECK = "Arbiter price check"
WEB_APP = "Arbiter web app"
SLOT_CHECK = "Arbiter slot check"
AMAZON_EXPORT = "Arbiter amazon export"
WALMART_EXPORT = "Arbiter walmart export"
TASK_NAMES = (PRICE_CHECK, WEB_APP, SLOT_CHECK, AMAZON_EXPORT, WALMART_EXPORT)
TASK_AUTHOR = "_Nick"
NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


class SchtasksError(RuntimeError):
    pass


@dataclass
class Task:
    name: str
    summary: str
    xml: str
    xml_path: Path

    def create_cmd(self) -> list[str]:
        return ["schtasks", "/Create", "/TN", self.name, "/XML", str(self.xml_path), "/F"]


def delete_cmd(name: str) -> list[str]:
    return ["schtasks", "/Delete", "/TN", name, "/F"]


def change_cmd(name: str, enable: bool) -> list[str]:
    return ["schtasks", "/Change", "/TN", name, "/ENABLE" if enable else "/DISABLE"]


def show(cmd: list[str]) -> str:
    return subprocess.list2cmdline(cmd)


def current_user() -> str:
    user = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    return f"{domain}\\{user}" if domain else user


def pythonw() -> Path:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return w if w.exists() else exe


def task_xml(description: str, trigger: str, command: Path, arguments: str, workdir: Path, user: str,
             time_limit: str, instances: str = "IgnoreNew", enabled: bool = True) -> str:
    e = escape
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="{NS}">
  <RegistrationInfo>
    <Author>{e(TASK_AUTHOR)}</Author>
    <Description>{e(description)}</Description>
  </RegistrationInfo>
  <Triggers>
{trigger}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{e(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>{instances}</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>{"true" if enabled else "false"}</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{time_limit}</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{e(str(command))}</Command>
      <Arguments>{e(arguments)}</Arguments>
      <WorkingDirectory>{e(str(workdir))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def install_plan(settings: Settings, user: str | None = None, python: Path | None = None,
                 project: Path = PROJECT_ROOT, out_dir: Path | None = None, today: date | None = None) -> list[Task]:
    user = user or current_user()
    python = python or pythonw()
    out_dir = out_dir or DATA_DIR / "schedule"
    at = settings.schedule.daily_at
    daily = daily_trigger(today, at)
    logon = f"""    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(user)}</UserId>
    </LogonTrigger>"""
    plan = [
        Task(PRICE_CHECK, f"daily at {at}, runs `arbiter run --store amazon --trigger schedule` (only when you are logged on)"
             + ("" if settings.schedule.amazon_read else "; created paused (schedule.amazon_read is off)"),
             task_xml("Grocery Price Arbiter: reads Amazon prices each morning. Walmart comes from your list export.",
                      daily, python, "-m arbiter.cli run --store amazon --trigger schedule", project, user,
                      "PT3H",  # 60-minute run cap, the blocked retry's 20-minute wait, then the retry
                      enabled=settings.schedule.amazon_read),
             out_dir / "price-check.xml"),
        Task(WEB_APP, "at logon, runs `arbiter serve` (http://127.0.0.1:%d)" % settings.web.port,
             task_xml("Grocery Price Arbiter: the review web app on this computer only.",
                      # No time limit. "Run" while it runs restarts it: Task Scheduler stops the old
                      # instance and `arbiter serve` stops any old server still on the port.
                      logon, python, "-m arbiter.cli serve", project, user, "PT0S", instances="StopExisting"),
             out_dir / "web-app.xml"),
    ]
    if settings.slots.enabled and settings.slots.times:
        times = sorted(set(settings.slots.times))
        plan.append(Task(
            SLOT_CHECK, f"daily at {', '.join(times)}, runs `arbiter slots check` (one Amazon page; only when you are logged on)",
            task_xml("Grocery Price Arbiter: checks whether Amazon same-day grocery slots are open (one product page).",
                     "\n".join(daily_trigger(today, t) for t in times), python, "-m arbiter.cli slots check",
                     project, user, "PT15M"),
            out_dir / "slot-check.xml"))
    if settings.amazon.export_enabled and settings.amazon.list_url:
        export_at = settings.amazon.export_at
        plan.append(Task(
            AMAZON_EXPORT, f"daily at {export_at}, runs `arbiter export-amazon` (saves Amazon List TSV to Downloads; only when you are logged on)",
            task_xml("Grocery Price Arbiter: exports the Amazon Arbiter List to the Downloads folder each morning.",
                     daily_trigger(today, export_at), python, "-m arbiter.cli export-amazon",
                     project, user, "PT15M"),
            out_dir / "amazon-export.xml"))
    if settings.walmart.export_enabled and settings.walmart.list_url and settings.walmart.export_times:
        wtimes = sorted(set(settings.walmart.export_times))
        plan.append(Task(
            WALMART_EXPORT, f"daily at {', '.join(wtimes)}, runs `arbiter export-walmart` (one Walmart List page per slot; writes TSV once all pages are collected; only when you are logged on)",
            task_xml("Grocery Price Arbiter: collects one Walmart List page per slot and writes Walmart-List-*.tsv to Downloads once complete.",
                     "\n".join(daily_trigger(today, t) for t in wtimes), python, "-m arbiter.cli export-walmart",
                     project, user, "PT15M"),
            out_dir / "walmart-export.xml"))
    return plan


def daily_trigger(today: date | None, at: str) -> str:
    start = f"{(today or date.today()).isoformat()}T{at}:00"
    return f"""    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>"""


def write_xml(plan: list[Task]) -> None:
    for task in plan:
        task.xml_path.parent.mkdir(parents=True, exist_ok=True)
        task.xml_path.write_text(task.xml, encoding="utf-16")  # schtasks /XML wants UTF-16


def run_schtasks(cmd: list[str]) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    out = (p.stdout + p.stderr).strip()
    if p.returncode != 0:
        raise SchtasksError(f"{show(cmd)} failed: {out}")
    return out
