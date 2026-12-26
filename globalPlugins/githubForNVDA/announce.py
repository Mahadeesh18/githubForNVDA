# GitHub for NVDA
# Copyright (C) 2025-2026 Mahadeesh and contributors
# This file is covered by the GNU General Public License, version 2.

"""Notifications from the developer to everyone who uses the add-on.

The message is a small file, announcement.json, in the add-on's own repository. Everyone can read it,
but GitHub only lets people with write access to that repository change it, so only they can send one.
No password or token is stored in the add-on for this."""

import base64
import json
import threading
import time

import addonHandler
import globalVars
import wx

from .core import (
	AccessibleDialog, ask_form, confirm, escape_label, get_pref, gh, has_token, open_url, run_async, say,
	open_window_count, parse_github_link, set_pref, show_modal,
)
from .updater import REPO

addonHandler.initTranslation()

PATH = f"/repos/{REPO}/contents/notification_from_developer.json"
is_developer = False  # True when your token may write to the add-on's repository


OPEN_WAYS = ["addon", "browser"]


def clean_buttons(buttons):
	"""Only named buttons with a usable https link are ever shown."""
	found = []
	for item in buttons if isinstance(buttons, list) else []:
		if not isinstance(item, dict):
			continue
		text, url = str(item.get("text", "")).strip(), str(item.get("url", "")).strip()
		if not text or not url.lower().startswith("https://") or " " in url:
			continue
		way = item.get("open", "browser")
		if way == "follow" or item.get("follow"):
			way = "addon"  # sent by an earlier test version
		if way == "addon" and not parse_github_link(url):
			way = "browser"
		found.append({"text": text, "url": url, "open": way if way in OPEN_WAYS else "browser"})
	return found


SIZES = [(_("Normal"), 1.0), (_("Large"), 1.4), (_("Very large"), 1.9)]
COLOURS = [
	(_("Default"), None), (_("Red"), "#B00020"), (_("Green"), "#0B6B0B"), (_("Blue"), "#0B3D91"),
	(_("Orange"), "#A35200"), (_("Purple"), "#5B148C"), (_("White"), "#FFFFFF"),
]
BACKGROUNDS = [
	(_("Default"), None), (_("Light yellow"), "#FFF8C4"), (_("Light blue"), "#E3F0FF"),
	(_("Light green"), "#E4F7E4"), (_("Black"), "#000000"),
]


def clean_style(style):
	style = style if isinstance(style, dict) else {}
	result = {}
	for key, options in (("size", SIZES), ("colour", COLOURS), ("background", BACKGROUNDS)):
		value = style.get(key)
		result[key] = value if isinstance(value, int) and 0 <= value < len(options) else 0
	for key in ("bold", "centre"):
		result[key] = bool(style.get(key))
	return result


class NotificationDialog(AccessibleDialog):
	"""A notification as users see it: the message, then one button for each link."""

	def __init__(self, parent, title, message, buttons, style=None):
		super().__init__(parent, title or _("Notification from the developer"), (640, 440))
		sizer = wx.BoxSizer(wx.VERTICAL)
		look = clean_style(style)
		scale = SIZES[look["size"]][1]
		if title:
			heading = wx.StaticText(self, label=escape_label(title))
			font = heading.GetFont()
			font.SetPointSize(int(font.GetPointSize() * scale * 1.3))
			font.SetWeight(wx.FONTWEIGHT_BOLD)
			heading.SetFont(font)
			sizer.Add(heading, 0, wx.ALL, 6)
		sizer.Add(wx.StaticText(self, label=_("&Message:")), 0, wx.ALL, 6)
		flags = wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2 | (wx.TE_CENTRE if look["centre"] else 0)
		view = wx.TextCtrl(self, value=message, style=flags)
		font = view.GetFont()
		font.SetPointSize(int(font.GetPointSize() * scale))
		if look["bold"]:
			font.SetWeight(wx.FONTWEIGHT_BOLD)
		view.SetFont(font)
		colour, background = COLOURS[look["colour"]][1], BACKGROUNDS[look["background"]][1]
		if background == "#000000" and not colour:
			colour = "#FFFFFF"  # default text would be black on black
		if background:
			view.SetBackgroundColour(background)
		if colour:
			view.SetForegroundColour(colour)
		sizer.Add(view, 1, wx.EXPAND | wx.ALL, 6)
		row = wx.WrapSizer(wx.HORIZONTAL)
		for item in buttons:
			self.add_button(row, escape_label(item["text"]), lambda e, item=item: self.press(item))
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.layout(sizer, focus=view)


	def press(self, item):
		if item["open"] == "addon":
			from .repos import open_link
			open_link(self, item["url"])
		else:
			open_url(item["url"])


class ComposeDialog(AccessibleDialog):
	"""Where the developer writes a notification."""

	def __init__(self, parent, title=None):
		super().__init__(parent, title or _("Send Notification to Users"), (640, 560))
		self.buttons = []
		self.look = clean_style({})
		sizer = wx.BoxSizer(wx.VERTICAL)

		def label(text):
			sizer.Add(wx.StaticText(self, label=text), 0, wx.ALL, 4)

		label(_("&Title:"))
		self.heading = wx.TextCtrl(self)
		sizer.Add(self.heading, 0, wx.EXPAND | wx.ALL, 4)
		label(_("&Message:"))
		self.message = wx.TextCtrl(self, style=wx.TE_MULTILINE)
		sizer.Add(self.message, 2, wx.EXPAND | wx.ALL, 4)
		label(_("&Link buttons:"))
		self.listbox = wx.ListBox(self)
		self.listbox.enter_action = self.edit
		self.listbox.delete_action = self.remove
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, 4)
		row = wx.WrapSizer(wx.HORIZONTAL)
		self.add_button(row, _("&Add Button"), lambda e: self.add())
		self.add_button(row, _("&Edit Button"), lambda e: self.edit())
		self.add_button(row, _("&Remove Button"), lambda e: self.remove())
		self.add_button(row, _("Text St&yle"), lambda e: self.choose_style())
		self.add_button(row, _("&Preview"), lambda e: self.preview())
		self.add_button(row, _("&Send"), lambda e: self.send())
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 4)
		self.layout(sizer, focus=self.heading)

	def _fill(self, index=0):
		names = dict(zip(OPEN_WAYS, (_("inside the add-on"), _("in the browser"))))
		self.listbox.Set([f"{b['text']}, {b['url']}, {names[b['open']]}" for b in self.buttons])
		if self.buttons:
			self.listbox.SetSelection(min(index, len(self.buttons) - 1))

	def _ask(self, old):
		values = ask_form(
			self, _("Link Button"),
			[
				(_("Button &name (what users see):"), "text", False, old.get("text", "")),
				(_("&Link (starts with https://):"), "url", False, old.get("url", "https://")),
			],
			choices=[(_("&When pressed:"), "open", [
				_("Open inside the add-on"), _("Open in the browser"),
			], OPEN_WAYS.index(old.get("open", "addon")))],
			ok_label=_("&OK"),
		)
		if not values:
			return None
		way = OPEN_WAYS[values["open"]]
		cleaned = clean_buttons([dict(values, open=way)])
		if not cleaned:
			say(_("Enter a button name and a link that starts with https://"))
		elif cleaned[0]["open"] != way:
			say(_("Only GitHub links open inside the add-on."))
		else:
			return cleaned[0]
		return None

	def add(self):
		item = self._ask({})
		if item:
			self.buttons.append(item)
			self._fill(len(self.buttons) - 1)

	def edit(self):
		index = self.listbox.GetSelection()
		if index == wx.NOT_FOUND:
			say(_("Add a button first."))
			return
		item = self._ask(self.buttons[index])
		if item:
			self.buttons[index] = item
			self._fill(index)

	def remove(self):
		index = self.listbox.GetSelection()
		if index != wx.NOT_FOUND:
			del self.buttons[index]
			self._fill(index)
			say(_("Removed."))

	def choose_style(self):
		values = ask_form(
			self, _("Text Style"), [],
			choices=[
				(_("Text &size:"), "size", [n for n, _v in SIZES], self.look["size"]),
				(_("Text &colour:"), "colour", [n for n, _v in COLOURS], self.look["colour"]),
				(_("&Background colour:"), "background", [n for n, _v in BACKGROUNDS], self.look["background"]),
			],
			checks=[
				(_("B&old text"), "bold", self.look["bold"]), (_("Ce&ntre the text"), "centre", self.look["centre"]),
			],
		)
		if values:
			self.look = clean_style(values)

	def preview(self):
		show_modal(NotificationDialog(
			self, self.heading.GetValue().strip(), self.message.GetValue(), self.buttons, self.look))

	def written(self):
		"""Everything that was composed, or None if there is no message yet."""
		message = self.message.GetValue().strip()
		if not message:
			say(_("Write a message first."))
			return None
		return {
			"title": self.heading.GetValue().strip(), "message": message,
			"buttons": list(self.buttons), "style": dict(self.look),
		}

	def send(self):
		values = self.written()
		if not values:
			return
		if not confirm(self, _("Send this to everyone who uses the add-on? It will be public."), _("Send Notification")):
			return
		number = str(int(time.time()))
		data = dict(values, id=number)
		content = json.dumps(data, ensure_ascii=False).encode("utf-8")

		def work():
			old = gh("GET", PATH)
			if not old.ok and old.code != 404:
				return old
			body = {"message": "Send a notification to users", "content": base64.b64encode(content).decode("ascii")}
			if old.ok:
				body["sha"] = old.data["sha"]
			return gh("PUT", PATH, body=body)

		def done(res):
			if res.ok:
				set_pref("announcementSeen", number)  # no need to show you your own message
				say(_("Notification sent."))
				self.EndModal(wx.ID_OK)
			else:
				say(_("The notification was not sent.") + " " + res.message)

		say(_("Sending."))
		self.run(work, done)


def find_developer():
	"""Call once at startup: decides whether the Send Notification entry is offered."""
	global is_developer
	is_developer = False
	if globalVars.appArgs.secure or not has_token():
		return

	def done(res):
		global is_developer
		if res.ok and isinstance(res.data, dict):
			is_developer = bool((res.data.get("permissions") or {}).get("push"))
			if is_developer:
				from .feedback import watcher
				watcher.start()

	run_async(lambda: gh("GET", f"/repos/{REPO}"), done)


_showing = False
_waiting_for = None  # the message already spoken about while another window was open


def check(parent, background=False):
	"""Show a notification you have not seen yet."""
	if globalVars.appArgs.secure:
		return

	def done(res):
		global _showing, _waiting_for
		if not res.ok:
			return  # nothing sent yet, or offline: the next look tries again
		try:
			data = json.loads(res.data.decode("utf-8"))
			number, message = str(data["id"]), str(data["message"])
			title, buttons = str(data.get("title", "")), clean_buttons(data.get("buttons"))
		except (ValueError, KeyError, TypeError, AttributeError):
			return
		if _showing or number == get_pref("announcementSeen") or not parent:
			return
		from .notify import alert_sound
		if background and open_window_count():
			# Do not open a window on top of your work: say it once, and show it when you are done.
			if number != _waiting_for:
				_waiting_for = number
				alert_sound()
				say(_("New notification from the developer. It opens when you close this window."))
			return
		set_pref("announcementSeen", number)
		alert_sound()
		_showing = True
		try:
			show_modal(NotificationDialog(parent, title, message, buttons, data.get("style")))
		finally:
			_showing = False

	run_async(lambda: gh("GET", PATH, accept="application/vnd.github.raw+json", binary=True), done)


class Listener:
	"""Looks for notifications and replies every few minutes."""

	def __init__(self):
		self.stopping = threading.Event()

	def start(self):
		self.stopping = threading.Event()
		threading.Thread(
			target=self._loop, args=(self.stopping,), name="githubForNVDAmessages", daemon=True).start()

	def stop(self):
		self.stopping.set()

	def _loop(self, stopping):
		delay = 15
		while not stopping.wait(delay):
			wx.CallAfter(self.look)
			# GitHub allows only a few requests an hour without a token.
			delay = 120 if has_token() else 600

	def look(self):
		import gui
		from .feedback import check_replies
		check(gui.mainFrame, background=True)
		check_replies(None, background=True)


listener = Listener()


def send(parent):
	show_modal(ComposeDialog(parent))
