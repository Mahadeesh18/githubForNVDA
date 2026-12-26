# GitHub for NVDA
# Copyright (C) 2025-2026 Mahadeesh and contributors
# This file is covered by the GNU General Public License, version 2.

"""Download Counts: watch how often the files of releases are downloaded."""

import json
import os
import threading
import time
from datetime import datetime, timezone

import addonHandler
import wx
from logHandler import log

from .core import (
	AccessibleDialog, TextViewDialog, config_dir, confirm, copy_to_clipboard, get_pref, gh_paged, parse_repo_reference,
	prompt_text, say, show_modal,
)

addonHandler.initTranslation()

_lock = threading.Lock()
_checking = threading.Lock()
INTERVALS = [(0, _("Off")), (900, _("15 minutes")), (3600, _("1 hour")), (21600, _("6 hours")), (86400, _("24 hours"))]
SORTS = [
	("most", _("Most downloads")), ("least", _("Least downloads")),
	("new", _("Most new downloads")), ("new_least", _("Least new downloads")),
	("recent", _("Newest release first")), ("name", _("Name, A to Z")), ("za", _("Name, Z to A")),
]


def _sorted(data):
	order = get_pref("downloadSort")
	repos = list(data)
	if order in ("name", "za"):
		return sorted(repos, key=str.lower, reverse=order == "za")

	def new(i):
		return i.get("total", 0) - i.get("seen", i.get("total", 0))

	if order == "least":
		return sorted(repos, key=lambda r: data[r].get("total", float("inf")))
	if order == "new_least":
		return sorted(repos, key=lambda r: new(data[r]))
	if order == "new":
		return sorted(repos, key=lambda r: new(data[r]), reverse=True)
	if order == "recent":
		return sorted(repos, key=lambda r: (data[r].get("releases") or [{}])[0].get("date") or "", reverse=True)
	return sorted(repos, key=lambda r: data[r].get("total", -1), reverse=True)


def _ago(seconds):
	minutes = int(max(0, seconds) // 60)
	for size, one, many in (
		(525600, _("1 year ago"), _("{n} years ago")), (43200, _("1 month ago"), _("{n} months ago")),
		(1440, _("1 day ago"), _("{n} days ago")), (60, _("1 hour ago"), _("{n} hours ago")),
	):
		if minutes >= size:
			return one if minutes // size == 1 else many.format(n=minutes // size)
	return _("{n} min ago").format(n=minutes)


def _count(release):
	return sum(n for _name, n in release["files"])


def _released(release):
	if not release.get("date"):
		return ""
	when = datetime.strptime(release["date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
	age = (datetime.now(timezone.utc) - when).total_seconds()
	return f"{when:%Y / %m / %d %H:%M} UTC ({_ago(age)})"


def _release_lines(release):
	kind = _("pre-release") if release.get("pre") else _("stable release")
	lines = [f"{release['tag']}: {kind}."]
	if release.get("date"):
		lines.append(_("Released: {value}").format(value=_released(release)))
	lines.append(_("Downloads: {value}").format(value=_count(release)))
	return lines


def _details_text(repo, info):
	releases = info.get("releases", [])
	total = str(info.get("total", 0))
	if len(releases) > 1:
		total += " (" + " + ".join(str(_count(r)) for r in reversed(releases)) + ")"  # oldest first
	lines = [
		_("Repository: {value}").format(value=repo),
		_("Address: {value}").format(value=f"https://github.com/{repo}"),
		_("Downloads of all releases: {value}").format(value=total),
		_("Number of releases: {value}").format(value=len(releases)),
	]
	if releases:
		lines += ["", _("Latest release:")] + _release_lines(releases[0])
	if len(releases) > 1:
		lines += ["", _("Older releases:")]
		for index, release in enumerate(releases[1:]):
			lines += ([""] if index else []) + _release_lines(release)
	checked = info.get("checked")
	value = _ago(time.time() - checked) if checked else _("not checked with Check Now yet")
	lines += ["", _("Last fetched: {value}").format(value=value)]
	return "\n".join(lines)


def _path():
	return os.path.join(config_dir(), "downloads.json")


def load():
	try:
		with open(_path(), encoding="utf-8") as f:
			return json.load(f)
	except FileNotFoundError:
		return {}
	except (OSError, ValueError):
		log.error("GitHub for NVDA: could not read the download list", exc_info=True)
		return {}


def _save(data):
	# Write a new file and swap it in, so a crash cannot leave a half written list behind.
	temp = _path() + ".tmp"
	with open(temp, "w", encoding="utf-8") as f:
		json.dump(data, f)
	os.replace(temp, _path())


def change(repo, **values):
	with _lock:
		data = load()
		if repo in data:
			data[repo].update(values)
			_save(data)


def fetch(repo):
	res = gh_paged(f"/repos/{repo}/releases")
	if not res.ok:
		return res.message
	releases = [
		{
			"tag": r.get("tag_name", ""), "date": r.get("published_at") or "", "pre": bool(r.get("prerelease")),
			"files": [(a["name"], a["download_count"]) for a in r.get("assets", [])],
		}
		for r in res.data if not r.get("draft")
	]
	total = sum(n for r in releases for _name, n in r["files"])
	return {"total": total, "latest": releases[0]["tag"] if releases else "", "releases": releases, "fetched": time.time()}


def check_all(manual=False):
	"""Runs on a worker thread. Speaks what is new since the last check.

	Only a check you ask for reports errors, so being offline does not interrupt you again and again.
	"""
	with _checking:
		_check_all(manual)


def _check_all(manual):
	news = []
	for repo, old in load().items():
		new = fetch(repo)
		if isinstance(new, str):
			if manual:
				news.append(f"{repo}: {new}")
			continue
		if "total" in old:
			if new["latest"] and new["latest"] not in [r["tag"] for r in old.get("releases", [])]:
				news.append(_("{repo}: new release {tag}").format(repo=repo, tag=new["latest"]))
			more = new["total"] - old["total"]
			if more > 0:
				news.append(_("{repo}: {count} new downloads").format(repo=repo, count=more))
		if manual:
			new["checked"] = time.time()  # "Last fetched" counts from your last Check Now
		change(repo, **new)
	if news:
		from .notify import alert_sound
		alert_sound()
		say(". ".join(news))
	elif manual:
		say(_("No new downloads."))


class Watcher:
	def __init__(self):
		self.wake = threading.Event()
		self.stopping = False

	def start(self):
		threading.Thread(target=self._loop, name="githubForNVDAdownloads", daemon=True).start()

	def stop(self):
		self.stopping = True
		self.wake.set()

	def _loop(self):
		self.wake.wait(60)
		while not self.stopping:
			self.wake.clear()
			try:
				seconds = int(get_pref("downloadCheckSeconds"))
				if seconds and load():
					check_all()
			except Exception:
				log.error("GitHub for NVDA: download check failed", exc_info=True)
				seconds = 3600
			self.wake.wait(seconds or None)


watcher = Watcher()


class DownloadsDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("Download Counts"), (600, 440))
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("&Repositories:")), 0, wx.ALL, 6)
		self.listbox = wx.ListBox(self)
		self.listbox.enter_action = self.details
		self.listbox.delete_action = self.remove
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, 6)
		row = wx.BoxSizer(wx.HORIZONTAL)
		self.add_button(row, _("&Add Repository"), lambda e: self.add())
		self.add_button(row, _("&Details"), lambda e: self.details())
		self.add_button(row, _("Re&move Repository"), lambda e: self.remove())
		self.add_button(row, _("&Check Now"), lambda e: self.check_now())
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.fill()
		self.layout(sizer, focus=self.listbox)

	def fill(self):
		index = self.listbox.GetSelection()
		chosen = self.repos[index] if 0 <= index < len(getattr(self, "repos", [])) else None
		data = load()
		self.repos = _sorted(data)
		index = self.repos.index(chosen) if chosen in self.repos else max(0, index)
		lines = []
		for repo in self.repos:
			info = data[repo]
			if "total" not in info:
				lines.append(_("{repo}, not checked yet").format(repo=repo))
				continue
			more = info["total"] - info.get("seen", info["total"])
			line = _("{repo}, {total} downloads").format(repo=repo, total=info["total"])
			if more > 0:
				line += _(", {count} new").format(count=more)
			if info.get("latest"):
				line += _(", latest {tag}").format(tag=info["latest"])
			lines.append(line)
		self.listbox.Set(lines)
		if lines:
			self.listbox.SetSelection(min(index, len(lines) - 1))

	def selected(self):
		index = self.listbox.GetSelection()
		if index == wx.NOT_FOUND:
			say(_("Add a repository first."))
			return None
		return self.repos[index]

	def add(self):
		text = prompt_text(self, _("Add Repository"), _("Repository (&owner/repo or link):"))
		if not text:
			return
		ref = parse_repo_reference(text.strip())
		if not ref:
			say(_("Enter a repository as owner/repo."))
			return
		repo = ref if isinstance(ref, str) else "/".join(ref[:2])

		if repo.lower() in [r.lower() for r in load()]:
			say(_("This repository is already in the list."))
			return

		def done(info):
			if isinstance(info, dict):
				with _lock:
					data = load()
					data[repo] = dict(info, seen=info["total"], checked=time.time())
					_save(data)
				self.fill()
				say(_("Added."))
			else:
				say(getattr(info, "message", info))

		self.run(lambda: fetch(repo), done)

	def remove(self):
		repo = self.selected()
		if repo and confirm(self, _("Remove {repo} from the list?").format(repo=repo), _("Remove Repository"), default_no=True):
			with _lock:
				data = load()
				data.pop(repo, None)
				_save(data)
			self.fill()
			say(_("Removed."))

	def check_now(self):
		if not self.repos:
			say(_("Add a repository first."))
			return
		say(_("Checking."))
		self.run(lambda: check_all(manual=True), lambda result: self.fill())

	def details(self):
		repo = self.selected()
		if not repo:
			return

		def show(problem=None):
			info = load()[repo]
			text = _details_text(repo, info)
			if problem:
				text = f"{problem}\n\n{text}"
			change(repo, seen=info.get("total", 0))
			copy = (_("&Copy Details"), lambda window: copy_to_clipboard(window.text.GetValue(), _("Details copied.")))
			show_modal(TextViewDialog(self, repo, text, buttons=[copy]))
			self.fill()

		def done(new):
			if isinstance(new, dict):
				change(repo, **new)
				show()
			else:
				show(getattr(new, "message", new))

		releases = load()[repo].get("releases")
		if releases is not None and all("date" in release for release in releases):
			show()  # what the last check found; only Check Now counts as fetching again
			return
		say(_("Getting details."))
		self.run(lambda: fetch(repo), done)


def show_downloads(parent):
	show_modal(DownloadsDialog(parent))
