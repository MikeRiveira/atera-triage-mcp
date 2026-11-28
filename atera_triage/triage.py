"""Triage rules: turn raw Atera data into "what needs me first".

Everything here is a pure function of the data and the current time, so the
rules are easy to test and to reason about.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

OPEN_STATUSES = {"Open", "Pending"}
PRIORITY_WEIGHT = {"Critical": 30, "High": 20, "Medium": 10, "Low": 0}
SEVERITY_ORDER = {"Critical": 0, "Warning": 1, "Information": 2}


def parse_time(value: Any) -> dt.datetime | None:
    """Parse Atera's ISO timestamps (with or without a zone; Atera uses UTC)."""
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def hours_since(value: Any, now: dt.datetime) -> float | None:
    moment = parse_time(value)
    return None if moment is None else (now - moment).total_seconds() / 3600


def _ago(hours: float) -> str:
    if hours < 1:
        return f"{max(1, round(hours * 60))} min"
    if hours < 48:
        return f"{round(hours)} h"
    return f"{round(hours / 24)} days"


@dataclass
class RankedTicket:
    ticket_id: int
    title: str
    site: str
    status: str
    priority: str
    level: str          # critical | high | normal | waiting_on_user
    score: int
    reasons: list[str] = field(default_factory=list)


def rank_ticket(t: dict[str, Any], now: dt.datetime) -> RankedTicket:
    """Score one open ticket. Higher score = handle sooner."""
    priority = t.get("TicketPriority") or "Medium"
    score = PRIORITY_WEIGHT.get(priority, 10)
    reasons: list[str] = []

    created_h = hours_since(t.get("TicketCreatedDate"), now) or 0
    user_h = hours_since(t.get("LastEndUserCommentTimestamp"), now)
    tech_h = hours_since(t.get("LastTechnicianCommentTimestamp"), now)

    if tech_h is None:
        # Nobody from IT has replied yet.
        waiting_h = created_h
        reasons.append(f"no reply from IT yet ({_ago(created_h)} old)")
        waiting_on_us = True
    elif user_h is not None and user_h < tech_h:
        # The user wrote after our last reply.
        waiting_h = user_h
        reasons.append(f"user replied {_ago(user_h)} ago")
        waiting_on_us = True
    else:
        waiting_h = 0.0
        waiting_on_us = False

    if waiting_on_us:
        score += 15 + min(int(waiting_h), 72)
        if waiting_h >= 24:
            score += 40
            reasons.insert(0, "waiting on IT over 24 h")

    due = parse_time(t.get("FirstResponseDueDate"))
    if due and tech_h is None and now > due:
        score += 30
        reasons.insert(0, "first-response SLA missed")

    if priority in ("Critical", "High"):
        reasons.append(f"{priority.lower()} priority")

    if not waiting_on_us:
        level = "waiting_on_user"
    elif score >= 70:
        level = "critical"
    elif score >= 40:
        level = "high"
    else:
        level = "normal"

    return RankedTicket(
        ticket_id=int(t.get("TicketID", 0)),
        title=str(t.get("TicketTitle", "")),
        site=str(t.get("CustomerName") or "Unassigned"),
        status=str(t.get("TicketStatus", "")),
        priority=priority,
        level=level,
        score=score,
        reasons=reasons,
    )


def rank_queue(tickets: list[dict[str, Any]], now: dt.datetime) -> list[RankedTicket]:
    """Rank every open ticket, most urgent first. Duplicate titles from the same
    user (a common HR form double-submit) are folded into the first one."""
    seen: set[tuple[str, str]] = set()
    ranked = []
    for t in tickets:
        if t.get("TicketStatus") not in OPEN_STATUSES:
            continue
        key = (str(t.get("TicketTitle", "")).strip().lower(), str(t.get("EndUserID") or t.get("EndUserEmail") or ""))
        if key in seen and key[1]:
            continue
        seen.add(key)
        ranked.append(rank_ticket(t, now))
    order = {"critical": 0, "high": 1, "normal": 2, "waiting_on_user": 3}
    return sorted(ranked, key=lambda r: (order[r.level], -r.score, r.ticket_id))


def site_health(agents: list[dict[str, Any]], now: dt.datetime) -> list[dict[str, Any]]:
    """Group devices by site (Atera customer) with online counts and offline machines."""
    sites: dict[str, dict[str, Any]] = {}
    for a in agents:
        name = str(a.get("CustomerName") or "Unassigned")
        site = sites.setdefault(name, {"site": name, "devices": 0, "online": 0, "offline": []})
        site["devices"] += 1
        if a.get("Online"):
            site["online"] += 1
        else:
            last = hours_since(a.get("LastSeen"), now)
            site["offline"].append({
                "machine": a.get("MachineName", "?"),
                "last_seen": f"{_ago(last)} ago" if last is not None else "unknown",
                "_hours": last if last is not None else 1e9,
            })
    result = []
    for site in sites.values():
        site["offline"].sort(key=lambda m: -m["_hours"])  # longest offline first
        for machine in site["offline"]:
            del machine["_hours"]
        site["offline_count"] = len(site["offline"])
        result.append(site)
    return sorted(result, key=lambda s: (-s["offline_count"], s["site"]))


def open_alerts(alerts: list[dict[str, Any]], severity: str | None = None) -> list[dict[str, Any]]:
    """Unarchived alerts, most severe and newest first."""
    rows = [a for a in alerts if not a.get("Archived")]
    if severity:
        rows = [a for a in rows if str(a.get("Severity", "")).lower() == severity.lower()]
    rows.sort(key=lambda a: str(a.get("Created", "")), reverse=True)
    rows.sort(key=lambda a: SEVERITY_ORDER.get(a.get("Severity"), 3))
    return [{
        "alert_id": a.get("AlertID"),
        "severity": a.get("Severity"),
        "title": a.get("Title"),
        "machine": a.get("DeviceName") or a.get("MachineName"),
        "site": a.get("CustomerName"),
        "created": a.get("Created"),
    } for a in rows]


def workload(tickets: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    """Open tickets per technician: how many, how many wait on IT or are critical, and the
    oldest one each person has. A technician carrying 1.5x the team average (and at least 3)
    is flagged as overloaded. Unassigned tickets are listed separately."""
    by_id = {int(t.get("TicketID", 0)): t for t in tickets}
    techs: dict[str, dict[str, Any]] = {}
    unassigned = []
    for r in rank_queue(tickets, now):
        name = str(by_id[r.ticket_id].get("TechnicianFullName") or "").strip()
        age = hours_since(by_id[r.ticket_id].get("TicketCreatedDate"), now) or 0
        if not name:
            unassigned.append({"ticket_id": r.ticket_id, "title": r.title, "site": r.site, "level": r.level})
            continue
        tech = techs.setdefault(name, {"technician": name, "open": 0, "waiting_on_it": 0, "critical": 0,
                                       "oldest": None, "_age": -1.0})
        tech["open"] += 1
        tech["waiting_on_it"] += r.level != "waiting_on_user"
        tech["critical"] += r.level == "critical"
        if age > tech["_age"]:
            tech["_age"] = age
            tech["oldest"] = {"ticket_id": r.ticket_id, "title": r.title, "age": _ago(age)}
    rows = list(techs.values())
    average = sum(t["open"] for t in rows) / len(rows) if rows else 0
    for t in rows:
        del t["_age"]
        t["overloaded"] = t["open"] >= 3 and t["open"] >= 1.5 * average
    rows.sort(key=lambda t: (-t["waiting_on_it"], -t["critical"], -t["open"], t["technician"]))
    return {"team_average_open": round(average, 1), "technicians": rows,
            "unassigned": {"count": len(unassigned), "tickets": unassigned}}


def sla_report(tickets: list[dict[str, Any]], now: dt.datetime, stale_days: int = 7) -> dict[str, Any]:
    """SLA and stale-ticket report for a weekly review. Three lists:

    - first_response_missed: no IT reply yet and the first-response due date has passed
    - stale_waiting_on_it: the ball is with IT and nothing has happened for stale_days or more
    - stale_waiting_on_user: IT replied last over stale_days ago, so follow up or close it

    Duplicates are folded the same way as the queue. Each list is oldest first, and by_site
    counts problems per store so a slipping site stands out."""
    by_id = {int(t.get("TicketID", 0)): t for t in tickets}
    stale_h = stale_days * 24
    missed, stale_it, stale_user = [], [], []
    sites: dict[str, dict[str, Any]] = {}
    for r in rank_queue(tickets, now):
        t = by_id[r.ticket_id]
        stamps = [hours_since(t.get(k), now) for k in
                  ("TicketCreatedDate", "LastEndUserCommentTimestamp", "LastTechnicianCommentTimestamp")]
        idle_h = min((h for h in stamps if h is not None), default=0.0)
        row = {"ticket_id": r.ticket_id, "title": r.title, "site": r.site,
               "technician": str(t.get("TechnicianFullName") or "") or None,
               "_hours": idle_h}
        site = sites.setdefault(r.site, {"site": r.site, "first_response_missed": 0, "stale": 0})
        due = parse_time(t.get("FirstResponseDueDate"))
        if due and not t.get("LastTechnicianCommentTimestamp") and now > due:
            overdue_h = (now - due).total_seconds() / 3600
            missed.append(row | {"overdue_by": _ago(overdue_h), "_hours": overdue_h})
            site["first_response_missed"] += 1
        if idle_h >= stale_h:
            entry = row | {"last_activity": f"{_ago(idle_h)} ago"}
            if r.level == "waiting_on_user":
                stale_user.append(entry | {"suggestion": "follow up with the user or close the ticket"})
            else:
                stale_it.append(entry)
            site["stale"] += 1

    def finish(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows.sort(key=lambda x: (-x["_hours"], x["ticket_id"]))
        return [{k: v for k, v in x.items() if k != "_hours"} for x in rows]

    site_rows = [s for s in sites.values() if s["first_response_missed"] or s["stale"]]
    site_rows.sort(key=lambda s: (-(s["first_response_missed"] + s["stale"]), s["site"]))
    return {
        "stale_days": stale_days,
        "summary": {"first_response_missed": len(missed), "stale_waiting_on_it": len(stale_it),
                    "stale_waiting_on_user": len(stale_user)},
        "first_response_missed": finish(missed),
        "stale_waiting_on_it": finish(stale_it),
        "stale_waiting_on_user": finish(stale_user),
        "by_site": site_rows,
    }


def device_lookup(agents: list[dict[str, Any]], alerts: list[dict[str, Any]], query: str,
                  now: dt.datetime, limit: int = 25) -> dict[str, Any]:
    """Find devices whose machine name contains the query (case-insensitive), with online
    status, last seen, OS, site and any active alerts on that machine. Exact name matches come
    first, then offline machines, then by name."""
    q = query.strip().lower()
    if not q:
        raise ValueError("query must contain part of a machine name, e.g. 'HPK-PC-31'")
    by_machine: dict[str, list[dict[str, Any]]] = {}
    for a in open_alerts(alerts):
        by_machine.setdefault(str(a["machine"] or "").lower(), []).append(
            {k: a[k] for k in ("alert_id", "severity", "title", "created")})
    matches = [a for a in agents if q in str(a.get("MachineName") or "").lower()]
    matches.sort(key=lambda a: (str(a.get("MachineName") or "").lower() != q, bool(a.get("Online")),
                                str(a.get("MachineName") or "")))
    rows = []
    for a in matches[: max(1, min(limit, 100))]:
        name = str(a.get("MachineName") or "?")
        last = hours_since(a.get("LastSeen"), now)
        rows.append({
            "machine": name,
            "site": a.get("CustomerName"),
            "online": bool(a.get("Online")),
            "last_seen": "online now" if a.get("Online") else (f"{_ago(last)} ago" if last is not None else "unknown"),
            "os": a.get("OS") or a.get("OSType"),
            "agent_id": a.get("AgentID"),
            "alerts": by_machine.get(name.lower(), []),
        })
    return {"query": query, "count": len(matches), "devices": rows}


CLOSED_STATUSES = {"Resolved", "Closed"}


def weekly_summary(tickets: list[dict[str, Any]], agents: list[dict[str, Any]],
                   alerts: list[dict[str, Any]], now: dt.datetime, days: int = 7) -> dict[str, Any]:
    """What happened over the last `days` days, for a weekly team meeting or a note to the
    owner: tickets created and resolved (overall, by site and by technician), whether the
    backlog grew, SLA problems, devices offline now, new alerts, and plain-English highlights."""
    start = now - dt.timedelta(days=days)

    def in_period(value: Any) -> bool:
        moment = parse_time(value)
        return moment is not None and start <= moment <= now

    created = [t for t in tickets if in_period(t.get("TicketCreatedDate"))]
    resolved = [t for t in tickets if t.get("TicketStatus") in CLOSED_STATUSES
                and in_period(t.get("TicketResolvedDate") or t.get("TicketClosedDate"))]

    def count_by(rows: list[dict[str, Any]], key: str, label: str, empty: str) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for t in rows:
            name = str(t.get(key) or "").strip() or empty
            counts[name] = counts.get(name, 0) + 1
        return [{label: k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    queue = rank_queue(tickets, now)
    sla = sla_report(tickets, now, stale_days=days)["summary"]
    sites = site_health(agents, now)
    active = open_alerts(alerts)
    new_alerts = [a for a in active if in_period(a.get("created"))]
    offline = sum(s["offline_count"] for s in sites)
    created_by_site = count_by(created, "CustomerName", "site", "Unassigned")
    net = len(created) - len(resolved)

    highlights = []
    if net > 0:
        highlights.append(f"{len(created)} tickets opened and {len(resolved)} resolved: the backlog grew by {net}.")
    elif net < 0:
        highlights.append(f"{len(created)} tickets opened and {len(resolved)} resolved: the backlog shrank by {-net}.")
    else:
        highlights.append(f"{len(created)} tickets opened and {len(resolved)} resolved: the backlog held steady.")
    if created_by_site:
        top = created_by_site[0]
        highlights.append(f"Busiest site: {top['site']} with {top['count']} new ticket(s).")
    if sla["first_response_missed"]:
        highlights.append(f"{sla['first_response_missed']} open ticket(s) missed the first-response SLA.")
    stale = sla["stale_waiting_on_it"] + sla["stale_waiting_on_user"]
    if stale:
        highlights.append(f"{stale} ticket(s) have had no activity for {days}+ days.")
    if offline:
        worst = sites[0]
        highlights.append(f"{offline} device(s) offline now, most at {worst['site']} ({worst['offline_count']}).")
    critical = sum(a["severity"] == "Critical" for a in active)
    if critical:
        highlights.append(f"{critical} critical alert(s) still active.")

    return {
        "period": {"days": days, "from": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "to": now.strftime("%Y-%m-%dT%H:%M:%SZ")},
        "highlights": highlights,
        "tickets": {
            "created": len(created),
            "resolved": len(resolved),
            "net_change": net,
            "open_now": len(queue),
            "critical_now": sum(r.level == "critical" for r in queue),
            "created_by_site": created_by_site,
            "resolved_by_technician": count_by(resolved, "TechnicianFullName", "technician", "Unassigned"),
        },
        "sla": sla,
        "devices": {"total": sum(s["devices"] for s in sites), "offline_now": offline},
        "alerts": {"active": len(active), "new_in_period": len(new_alerts), "critical_active": critical},
    }


def brief(tickets: list[dict[str, Any]], agents: list[dict[str, Any]],
          alerts: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    """A morning summary across the queue, devices and alerts."""
    queue = rank_queue(tickets, now)
    sites = site_health(agents, now)
    active = open_alerts(alerts)
    return {
        "tickets": {
            "open": len(queue),
            "critical": sum(r.level == "critical" for r in queue),
            "waiting_on_it": sum(r.level != "waiting_on_user" for r in queue),
            "top": [{"ticket_id": r.ticket_id, "title": r.title, "site": r.site, "why": r.reasons}
                    for r in queue[:3] if r.level != "waiting_on_user"],
        },
        "devices": {
            "total": sum(s["devices"] for s in sites),
            "offline": sum(s["offline_count"] for s in sites),
            "worst_site": sites[0]["site"] if sites and sites[0]["offline_count"] else None,
        },
        "alerts": {
            "critical": sum(a["severity"] == "Critical" for a in active),
            "warning": sum(a["severity"] == "Warning" for a in active),
        },
    }
