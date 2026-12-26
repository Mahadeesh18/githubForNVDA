# GitHub for NVDA
# Copyright (C) 2025-2026 Mahadeesh and contributors
# This file is covered by the GNU General Public License, version 2.

"""Tells you what others did with your repositories: stars, downloads, issues and more."""

import json
import os
import threading

import addonHandler
from logHandler import log

from .core import config_dir, get_pref, gh, has_token, say
from .notify import alert_sound

addonHandler.initTranslation()

KINDS = [
	("stars", _("Someone stars a repository")), ("downloads", _("Someone downloads a release")),
	("issues", _("Someone opens an issue")), ("comments", _("Someone comments on an issue")),
	("pulls", _("Someone opens a pull request")), ("forks", _("Someone forks a repository")),
	("followers", _("Someone follows you")),
]
INTERVALS = [(300, _("5 minutes")), (900, _("15 minutes")), (3600, _("1 hour"))]
MAX_REPOS = 30


def wanted():
	return {k for k in str(get_pref("activityKinds")).split(",") if k}


def _path():
	return os.path.join(config_dir(), "activity.json")


def describe(event, repo, me):
	"""(kind, sentence) for an event made by somebody else, or None."""
	who = (event.get("actor") or {}).get("login", "")
	if not who or who.lower() == me.lower():
		return None
	payload = event.get("payload") or {}
	if (payload.get("issue") or {}).get("title") == "[Feedback]":
		return None  # feedback has its own notification
	action, what = payload.get("action"), event.get("type")
	number = (payload.get("issue") or payload.get("pull_request") or {}).get("number")
	values = dict(who=who, repo=repo, number=number)
	if what == "WatchEvent":
		return "stars", _("{who} starred {repo}").format(**values)
	if what == "ForkEvent":
		return "forks", _("{who} forked {repo}").format(**values)
	if what == "IssuesEvent" and action == "opened":
		return "issues", _("{who} opened issue {number} in {repo}").format(**values)
	if what == "IssueCommentEvent" and action == "created":
		return "comments", _("{who} commented on number {number} in {repo}").format(**values)
	if what == "PullRequestEvent" and action == "opened":
		return "pulls", _("{who} opened pull request {number} in {repo}").format(**values)
	return None


def check(state):
	"""Worker thread. Updates state and returns the news. The first look only remembers what is there."""
	kinds, news = wanted(), []
	user = gh("GET", "/user")
	if not user.ok:
		return news
	me = user.data["login"]
	if state.get("user") != me:
		state.clear()
		state["user"] = me
	if "followers" in kinds:
		res = gh("GET", "/user/followers", params={"per_page": 100, "page": max(1, (user.data.get("followers", 0) + 99) // 100)})
		if res.ok:
			names = [f["login"] for f in res.data]
			if "followers" in state:
				news += [_("{who} follows you").format(who=n) for n in names if n not in state["followers"]]
			state["followers"] = names
	if not kinds - {"followers"}:
		return news
	repos = gh("GET", "/user/repos", params={"affiliation": "owner", "sort": "pushed", "per_page": MAX_REPOS})
	if not repos.ok:
		return news
	for repo in repos.data:
		name = repo["full_name"]
		known = state.setdefault("repos", {}).setdefault(name, {})
		if kinds - {"followers", "downloads"}:
			res = gh("GET", f"/repos/{name}/events", params={"per_page": 30})
			if res.ok:
				newest = max((int(e["id"]) for e in res.data), default=0)
				if "event" in known:
					for event in reversed(res.data):
						found = describe(event, name, me) if int(event["id"]) > known["event"] else None
						if found and found[0] in kinds:
							news.append(found[1])
				known["event"] = max(newest, known.get("event", 0))
		if "downloads" in kinds:
			res = gh("GET", f"/repos/{name}/releases", params={"per_page": 100})
			if res.ok:
				total = sum(a["download_count"] for r in res.data for a in r.get("assets", []))
				if "downloads" in known and total > known["downloads"]:
					news.append(_("{repo}: {count} new downloads").format(repo=name, count=total - known["downloads"]))
				known["downloads"] = total
		else:
			known.pop("downloads", None)
	return news


class Watcher:
	def __init__(self):
		self.wake = threading.Event()
		self.stopping = False

	def start(self):
		self.stopping = False
		self.wake.clear()
		threading.Thread(target=self._loop, name="githubForNVDAactivity", daemon=True).start()

	def stop(self):
		self.stopping = True
		self.wake.set()

	def _loop(self):
		self.wake.wait(30)
		while not self.stopping:
			self.wake.clear()
			seconds = 900
			try:
				seconds = get_pref("activitySeconds")
				if wanted() and has_token():
					try:
						with open(_path(), encoding="utf-8") as f:
							state = json.load(f)
					except (OSError, ValueError):
						state = {}
					news = check(state)
					with open(_path(), "w", encoding="utf-8") as f:
						json.dump(state, f)
					if news and not self.stopping:
						alert_sound()
						more = len(news) - 5
						say(". ".join(news[:5]) + (". " + _("And {count} more.").format(count=more) if more > 0 else ""))
			except Exception:
				log.error("GitHub for NVDA: activity check failed", exc_info=True)
			self.wake.wait(seconds)


watcher = Watcher()
