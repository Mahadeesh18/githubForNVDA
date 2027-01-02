import addonHandler
import base64
import core as nvdaCore
import globalVars
import gui
import hashlib
import json
import os
import random
import re
import sys
import tempfile
import threading
import time
import wx

from .core import run_with_progress

from .core import format_size

from .core import Result

from datetime import datetime, timezone
from logHandler import log
from .core import (
	AccessibleDialog,
	ask_form,
	cached_get,
	confirm,
	escape_label,
	get_pref,
	gh,
	has_token,
	open_url,
	run_async,
	say,
	say_after_close,
	parse_github_link,
	set_pref,
	show_modal,
	current_version,
	config_dir,
	TextViewDialog,
	copy_to_clipboard,
	parse_repo_reference,
	prompt_text,
)
from .notify import alert_sound, say_new


addonHandler.initTranslation()

from .core import _, _retranslators

REPO = "Mahadeesh18/githubForNVDA"
PATH = f"/repos/{REPO}/contents/notification_from_developer.json"
is_developer = False
confirmed = False


OPEN_WAYS = ["addon", "browser"]


def clean_buttons(buttons):
	found = []
	for item in buttons if isinstance(buttons, list) else []:
		if not isinstance(item, dict):
			continue
		text, url = str(item.get("text", "")).strip(), str(item.get("url", "")).strip()
		if not text or not url.lower().startswith("https://") or " " in url:
			continue
		way = item.get("open", "browser")
		if way == "follow" or item.get("follow"):
			way = "addon"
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
			colour = "#FFFFFF"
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
		self._fill()
		self.layout(sizer, focus=self.heading)

	def _fill(self, index=0):
		names = dict(zip(OPEN_WAYS, (_("inside the add-on"), _("in the browser"))))
		self.listbox.Set([f"{b['text']}, {b['url']}, {names[b['open']]}" for b in self.buttons] or [_("No buttons.")])
		self.listbox.SetSelection(max(0, min(index, len(self.buttons) - 1)))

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
		if not 0 <= index < len(self.buttons):
			say(_("Add a button first."))
			return
		item = self._ask(self.buttons[index])
		if item:
			self.buttons[index] = item
			self._fill(index)

	def remove(self):
		index = self.listbox.GetSelection()
		if 0 <= index < len(self.buttons):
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
		if not ask_two(
				_("Send this to everyone who uses the add-on? It will be public."), _("Send Notification"),
				_("&Send"), _("&Cancel"), parent=self):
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
				set_pref("announcementSeen", number)
				self.EndModal(wx.ID_OK)
				say_after_close(_("Notification sent successfully!"))
			else:
				say(_("The notification was not sent.") + " " + res.message)

		say(_("Sending."))
		self.run(work, done)


def find_developer():
	global is_developer, confirmed
	if globalVars.appArgs.secure or not has_token():
		is_developer, confirmed = False, True
		return
	confirmed = False
	_use(bool(get_pref("developerAccess")))

	def done(res):
		global confirmed
		if res.ok and isinstance(res.data, dict):
			access = bool((res.data.get("permissions") or {}).get("push"))
		elif res.code == 401:
			access = False
		else:
			return
		confirmed = True
		set_pref("developerAccess", access)
		_use(access)

	run_async(lambda: gh("GET", f"/repos/{REPO}"), done)


def _use(access):
	global is_developer
	is_developer = access
	if access:
		watcher = feedback_watcher
		watcher.start()

_message_showing = False
_waiting_for = None


def check(parent, background=False):
	if globalVars.appArgs.secure:
		return

	def done(res):
		global _message_showing, _waiting_for
		if not res.ok:
			return
		try:
			data = json.loads(res.data.decode("utf-8"))
			number, message = str(data["id"]), str(data["message"])
			title, buttons = str(data.get("title", "")), clean_buttons(data.get("buttons"))
		except (ValueError, KeyError, TypeError, AttributeError):
			return
		if _message_showing or number == get_pref("announcementSeen") or not parent:
			return
		from .notify import alert_sound, say_new
		if background:
			if number != _waiting_for:
				_waiting_for = number
				alert_sound()
				say_new(_("Notification from the developer"))
			return
		set_pref("announcementSeen", number)
		_message_showing = True
		try:
			show_modal(NotificationDialog(parent, title, message, buttons, data.get("style")))
		finally:
			_message_showing = False

	def fetch():
		if has_token():
			return cached_get(PATH, accept="application/vnd.github.raw+json", binary=True)
		url = f"https://raw.githubusercontent.com/{REPO}/HEAD/notification_from_developer.json"
		return gh("GET", url, auth=False, binary=True)

	run_async(fetch, done)


class Listener:

	def __init__(self):
		self.stopping = threading.Event()

	def start(self):
		self.stopping = threading.Event()
		threading.Thread(
			target=self._loop, args=(self.stopping,), name="githubForNVDAmessages", daemon=True).start()

	def stop(self):
		self.stopping.set()

	def _loop(self, stopping):
		delay = 5
		while not stopping.wait(delay):
			wx.CallAfter(self.look)
			delay = 15 if has_token() else 60
			if has_token() and not confirmed:
				delay = 5

	def look(self):
		import gui
		pass
		if not has_token():
			return
		if not confirmed:
			find_developer()
		if get_pref("developerDelivery") == "open":
			return
		check(gui.mainFrame, background=True)
		check_replies(None, background=True)


listener = Listener()


def send_notification(parent):
	show_modal(ComposeDialog(parent))


_busy = False


def _numbers(version):
	parts = [int(n) for n in re.findall(r"\d+", str(version))]
	while parts and parts[-1] == 0:
		parts.pop()
	return parts


def _fetch():
	res = gh("GET", f"/repos/{REPO}/releases", params={"per_page": 50})
	if res.code == 404:
		return None, None, None
	if not res.ok:
		return res.message, None, None
	stable = [r for r in res.data if not r.get("draft") and not r.get("prerelease")]
	if not stable:
		return None, None, None
	newest = max(stable, key=lambda r: _numbers(r.get("tag_name", "")))
	tag = newest.get("tag_name", "")
	if _numbers(tag) <= _numbers(current_version()):
		return None, None, None
	for asset in newest.get("assets", []):
		if asset.get("name", "").lower().endswith(".nvda-addon"):
			return None, tag, asset["browser_download_url"]
	return _("The new release has no add-on file."), None, None


def _download(url, post, cancel):
	res = gh("GET", url, auth=False, stream=True, timeout=120)
	if not res.ok:
		return res
	response, path = res.data, None
	try:
		total = int(response.headers.get("Content-Length") or 0)
		handle, path = tempfile.mkstemp(suffix=".nvda-addon")
		received = 0
		with os.fdopen(handle, "wb") as f:
			for chunk in response.iter_content(32768):
				if cancel.is_set():
					break
				f.write(chunk)
				received += len(chunk)
				if total:
					post(received * 100 // total, _("Downloading the update: {done} of {total}").format(
						done=format_size(received), total=format_size(total)))
		if not cancel.is_set() and (not total or received >= total):
			return Result(200, path, {})
		problem = "" if cancel.is_set() else _("The download stopped before the end.")
	except Exception as e:
		log.error("GitHub for NVDA: the update download failed", exc_info=True)
		problem = _("The update could not be downloaded: {error}").format(error=e)
	finally:
		response.close()
	if path:
		try:
			os.remove(path)
		except OSError:
			pass
	return Result(-2, problem, {})


class InstallingDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("Installing the update"), resizable=False)
		sizer = wx.BoxSizer(wx.VERTICAL)
		view = wx.TextCtrl(
			self, value=_("Installing the update. Press Cancel now if you do not want it."),
			size=(460, 70), style=wx.TE_MULTILINE | wx.TE_READONLY)
		sizer.Add(view, 0, wx.EXPAND | wx.ALL, 10)
		sizer.Add(wx.Button(self, wx.ID_CANCEL, _("&Cancel")), 0, wx.ALIGN_CENTER | wx.ALL, 6)
		self.layout(sizer, fit=True, focus=view)
		self.timer = wx.CallLater(5000, self._go)

	def _go(self):
		if self.alive:
			self.EndModal(wx.ID_OK)


def _update(url):
	def finished(res):
		global _busy
		_busy = False
		if res.code != 200:
			problem = res.data if isinstance(res.data, str) else res.message
			say_after_close(problem or _("The update was cancelled."))
			return
		dialog = InstallingDialog(gui.mainFrame)
		go = show_modal(dialog) == wx.ID_OK
		dialog.timer.Stop()
		if go:
			_install((None, res.data))
		else:
			try:
				os.remove(res.data)
			except OSError:
				pass
			say_after_close(_("The update was cancelled."))

	run_with_progress(
		gui.mainFrame, _("Updating GitHub for NVDA"), _("Downloading the update..."),
		lambda post, cancel: _download(url, post, cancel), finished, cancel_label=_("&Cancel"))


def _install(result):
	global _busy
	_busy = False
	problem, path = result if isinstance(result, tuple) else (result.message, None)
	if problem:
		say(problem)
		return
	try:
		bundle = addonHandler.AddonBundle(path)
		if bundle.manifest["name"] != "githubForNVDA":
			raise ValueError("The downloaded file is a different add-on")
		from addonHandler import addonVersionCheck
		if not addonVersionCheck.isAddonCompatible(bundle):
			say(_("This update is not compatible with your version of NVDA."))
			return
		old = [a for a in addonHandler.getAvailableAddons() if a.name == "githubForNVDA" and not a.isPendingInstall]
		addonHandler.installAddonBundle(bundle)
		for addon in old:
			if not addon.isPendingRemove:
				addon.requestRemove()
	except Exception:
		log.error("GitHub for NVDA: update failed", exc_info=True)
		say(_("The update could not be installed. See the NVDA log."))
		return
	finally:
		try:
			os.remove(path)
		except OSError:
			pass
	if ask_two(
			_("Update installed. Restart NVDA now?"), _("GitHub for NVDA"), _("&Restart NVDA"), _("&Later")):
		nvdaCore.restart()


def ask_two(message, title, yes_label, no_label, parent=None):
	dialog = wx.MessageDialog(parent or gui.mainFrame, message, title, wx.YES_NO | wx.ICON_QUESTION)
	dialog.SetYesNoLabels(yes_label, no_label)
	if parent is None:
		gui.mainFrame.prePopup()
	try:
		return dialog.ShowModal() == wx.ID_YES
	finally:
		if parent is None:
			gui.mainFrame.postPopup()
		dialog.Destroy()


def check_update(manual=False):
	global _busy
	if globalVars.appArgs.secure or _busy:
		return
	if any(a.name == "githubForNVDA" and a.isPendingInstall for a in addonHandler.getAvailableAddons()):
		if manual:
			say(_("An update is already installed. Restart NVDA to use it."))
		return
	_busy = True

	def done(result):
		global _busy
		_busy = False
		if not isinstance(result, tuple):
			result = (result.message, None, None)
		problem, version, url = result
		if version is None:
			if manual:
				say(problem or _("You have the latest version."))
			return
		text = _("Version {version} of GitHub for NVDA is available. Install it now?").format(version=version)
		from .notify import alert_sound, say_new
		alert_sound()
		if not manual:
			say_new(_("An update is available"))
		if ask_two(text, _("Update available"), _("&Update"), _("Remind me &later")):
			_busy = True
			_update(url)

	run_async(_fetch, done)


def check_on_startup():
	if get_pref("autoUpdate"):
		check_update()


TITLE = "[Feedback]"
_told = set()
_reply_showing = False
STORE = "usersfeedback.json"
OLD_REPLIES, OLD_KEY = "feedback_replies.json", "feedback_public_key.json"


class Problem(Exception):
	pass


def _local(name, value=None):
	path = os.path.join(config_dir(), name)
	if value is None:
		try:
			with open(path, encoding="utf-8") as f:
				return json.load(f)
		except FileNotFoundError:
			return {}
	with open(path + ".tmp", "w", encoding="utf-8") as f:
		json.dump(value, f)
	os.replace(path + ".tmp", path)


def _need(res):
	if not res.ok:
		raise Problem(res.message)
	return res.data


def _read(name):
	res = cached_get(f"/repos/{REPO}/contents/{name}")
	if res.code == 404:
		return None, None
	data = _need(res)
	return json.loads(base64.b64decode(data["content"]).decode("utf-8")), data["sha"]


def _write(name, value, sha, message):
	content = base64.b64encode(json.dumps(value, indent=1).encode("utf-8")).decode("ascii")
	body = {"message": message, "content": content}
	if sha:
		body["sha"] = sha
	_need(gh("PUT", f"/repos/{REPO}/contents/{name}", body=body))


def _store():
	value, sha = _read(STORE)
	store = {"public_key": None, "replies": {}, "feedback": []}
	if isinstance(value, dict):
		store.update(value)
	elif value is not None:
		store["feedback"] = value
	return store, sha


def _merge_old_files():
	old = {name: _read(name) for name in (OLD_KEY, OLD_REPLIES)}
	if all(value is None for value, _sha in old.values()):
		return
	store, sha = _store()
	store["public_key"] = store["public_key"] or (old[OLD_KEY][0] or {}).get("n")
	store["replies"] = dict(old[OLD_REPLIES][0] or {}, **store["replies"])
	_write(STORE, store, sha, "Keep all feedback data in one file")
	for name, (value, file_sha) in old.items():
		if value is not None:
			_need(gh("DELETE", f"/repos/{REPO}/contents/{name}", body={"message": "Moved into " + STORE, "sha": file_sha}))


def _task(function, done, window=None, quiet=False):
	def work():
		try:
			return True, function()
		except Exception as e:
			return False, str(e)

	def finished(result):
		ok, value = result if isinstance(result, tuple) else (False, result.message)
		if ok:
			done(value)
		elif not quiet:
			say(value)

	if window:
		window.run(work, finished)
	else:
		run_async(work, finished)


def send_feedback(parent):
	if not has_token():
		say(_("Set your token in the settings first, then you can send feedback."))
		return
	values = ask_form(
		parent, _("Send Feedback to Developer"), [(_("Your &feedback:"), "message", True, "")],
		ok_label=_("&Send"),
		intro=_("Only the developer can read your text. GitHub does show that your account sent something."),
	)
	if not values or not values["message"].strip():
		return
	message = values["message"].strip()[:20000]

	def work():
		public = _store()[0]["public_key"]
		if not public:
			raise Problem(_("The developer has not set up feedback yet. Please try again later."))
		mine = _local("feedback_user.json")
		if "key" not in mine:
			mine["key"] = new_key()
			_local("feedback_user.json", mine)
		body = seal(public, {"message": message, "key": mine["key"]["n"]})
		issue = _need(gh("POST", f"/repos/{REPO}/issues", body={"title": TITLE, "body": body}))
		mine.setdefault("sent", []).append(str(issue["number"]))
		_local("feedback_user.json", mine)

	say(_("Sending."))
	_task(work, lambda _result: say(_("Feedback sent successfully. Thank you!")))


def check_replies(parent, background=False):
	if globalVars.appArgs.secure:
		return

	def work():
		mine = _local("feedback_user.json")
		if not mine.get("sent"):
			return None
		replies = _store()[0]["replies"]
		found = []
		for number in mine["sent"]:
			try:
				reply = unseal(mine["key"], replies[number])
			except (KeyError, ValueError):
				continue
			if mine.setdefault("seen", {}).get(number) != reply["id"]:
				found.append((number, reply))
		return (mine, found) if found else None

	def done(result):
		global _reply_showing
		if not result or _reply_showing:
			return
		mine, found = result
		if background:
			new = {reply["id"] for _number, reply in found} - _told
			if new:
				_told.update(new)
				from .notify import say_new
				alert_sound()
				say_new(_("Developer reply for you"))
			return
		pass
		_reply_showing = True
		try:
			for number, reply in found:
				mine["seen"][number] = reply["id"]
				_local("feedback_user.json", mine)
				text = conversation(
					reply["message"], reply.get("history") or [reply["reply"]],
					_("You wrote:"), _("Developer's reply"))
				show_modal(NotificationDialog(
					parent or gui_frame(), reply.get("title") or _("Reply from the developer"), text,
					clean_buttons(reply.get("buttons")), reply.get("style")))
		finally:
			_reply_showing = False

	_task(work, done, quiet=background)


def gui_frame():
	import gui
	return gui.mainFrame


def _issues():
	found = _need(cached_get(f"/repos/{REPO}/issues", params={"state": "open", "per_page": 100}))
	return [i for i in found if i.get("title") == TITLE and "pull_request" not in i]


class FeedbackWatcher:

	def __init__(self):
		self.stopping = threading.Event()
		self.thread = None

	def start(self):
		if self.thread and self.thread.is_alive() and not self.stopping.is_set():
			return
		self.stopping = threading.Event()
		self.thread = threading.Thread(
			target=self._loop, args=(self.stopping,), name="githubForNVDAfeedback", daemon=True)
		self.thread.start()

	def stop(self):
		self.stopping.set()

	def _loop(self, stopping):
		while not stopping.is_set():
			try:
				self.look()
			except Exception:
				log.debugWarning("GitHub for NVDA: could not look for feedback", exc_info=True)
			stopping.wait(15)

	def look(self):
		announce = sys.modules[__name__]
		if not announce.is_developer:
			return
		waiting = [str(i["number"]) for i in _issues()]
		told = _local("feedback_announced.json").get("numbers", [])
		new = [i for i in _issues() if str(i["number"]) not in told]
		if new:
			_local("feedback_announced.json", {"numbers": waiting})
			alert_sound()
			from .notify import say_new
			say_new(". ".join(
				_("feedback received from {user}").format(user=i["user"]["login"]) for i in reversed(new)))


feedback_watcher = FeedbackWatcher()


def _developer_key(replace):
	_merge_old_files()
	key = _local("feedback_developer_key.json")
	store, sha = _store()
	public = store["public_key"]
	if key and key["n"] == public:
		return key
	if public and not replace:
		return None
	if not key:
		key = new_key()
		_local("feedback_developer_key.json", key)
	store["public_key"] = key["n"]
	_write(STORE, store, sha, "Set the feedback public key")
	return key


def _thread(key, item):
	try:
		return unseal(key, item["thread"])
	except (KeyError, ValueError):
		return []


def conversation(message, replies, you, other):
	parts = [f"{you}\n{message}"]
	for number, reply in enumerate(replies, 1):
		heading = f"{other}:" if len(replies) == 1 else f"{other} {number}:"
		parts.append(f"{heading}\n{reply}")
	return "\n\n".join(parts)


def _collect(key):
	store, sha = _store()
	known = {e["id"] for e in store["feedback"]}
	issues, added = _issues(), []
	for issue in issues:
		number = str(issue["number"])
		try:
			data = unseal(key, issue.get("body") or "")
			record = {
				"user": issue["user"]["login"], "date": issue["created_at"],
				"message": str(data["message"]), "key": str(data["key"]),
			}
		except (ValueError, KeyError, TypeError):
			continue
		if number not in known:
			store["feedback"].append({"id": number, "data": seal(key["n"], record)})
		added.append(issue)
	if added:
		_write(STORE, store, sha, "Save user feedback")
	for issue in added:
		res = gh("POST", "/graphql", body={
			"query": "mutation($id:ID!){deleteIssue(input:{issueId:$id}){clientMutationId}}",
			"variables": {"id": issue["node_id"]},
		})
		if not res.ok or (res.data or {}).get("errors"):
			gh("PATCH", f"/repos/{REPO}/issues/{issue['number']}", body={"state": "closed"})
	entries = []
	for item in store["feedback"]:
		try:
			entries.append(dict(unseal(key, item["data"]), id=item["id"], thread=_thread(key, item)))
		except (ValueError, KeyError):
			pass
	return sorted(entries, key=lambda e: e["date"], reverse=True)


def open_inbox(parent, replace=False):
	say(_("Loading feedback."))

	def work():
		key = _developer_key(replace)
		return None if key is None else (key, _collect(key))

	def done(result):
		if result is None:
			text = _("The feedback key was made on another computer. Copy feedback_developer_key.json from there "
				"to read it. Make a new key here instead? Feedback saved with the old key will not be readable here.")
			if confirm(parent, text, _("Users Feedback"), default_no=True, yes=_("Make New Key")):
				open_inbox(parent, True)
			return
		show_modal(InboxDialog(parent, *result))

	_task(work, done)


class EntryDialog(AccessibleDialog):

	def __init__(self, inbox, entry):
		title = _("Feedback from {user}").format(user=entry["user"])
		super().__init__(inbox, title, resizable=False)
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=escape_label(f"{title}, {entry['date'][:10]}")), 0, wx.ALL, 10)
		self.entry = entry
		self.view = view = wx.TextCtrl(self, size=(560, 240), style=wx.TE_MULTILINE | wx.TE_READONLY)
		self.show_conversation()
		sizer.Add(view, 1, wx.EXPAND | wx.ALL, 10)
		row = wx.BoxSizer(wx.HORIZONTAL)
		self.add_button(row, _("Re&ply"), lambda e: inbox.reply(entry, self))
		self.add_button(row, _("&Delete"), lambda e: inbox.delete(entry, self))
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.layout(sizer, fit=True, focus=view)

	def show_conversation(self):
		self.view.SetValue(conversation(
			self.entry["message"], self.entry.get("thread", []),
			_("{user} wrote:").format(user=self.entry["user"]), _("Your reply")))


class InboxDialog(AccessibleDialog):
	def __init__(self, parent, key, entries):
		super().__init__(parent, _("Users Feedback"), (700, 500))
		self.key, self.entries = key, entries
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("&Feedback:")), 0, wx.ALL, 6)
		self.listbox = wx.ListBox(self)
		self.listbox.enter_action = self.open_entry
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, 6)
		row = wx.BoxSizer(wx.HORIZONTAL)
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.fill()
		self.layout(sizer, focus=self.listbox)

	def fill(self):
		self.listbox.Set([
			f"{e['user']}, {e['date'][:10]}: {' '.join(e['message'].split())[:100]}" for e in self.entries
		] or [_("No feedback.")])
		self.listbox.SetSelection(0)

	def selected(self):
		index = self.listbox.GetSelection()
		return self.entries[index] if 0 <= index < len(self.entries) else None

	def open_entry(self):
		entry = self.selected()
		if entry:
			show_modal(EntryDialog(self, entry))

	def reply(self, entry, window):
		if not entry:
			return
		pass

		class ReplyDialog(ComposeDialog):
			def send(dialog):
				values = dialog.written()
				if not values:
					return
				answer = dict(
					title=values["title"], reply=values["message"], buttons=values["buttons"],
					style=values["style"], message=entry["message"], id=str(time.time()),
				)

				def work():
					store, sha = _store()
					item = next((e for e in store["feedback"] if e["id"] == entry["id"]), None)
					if item is None:
						raise Problem(_("This feedback has been deleted."))
					thread = _thread(self.key, item) + [answer["reply"]]
					item["thread"] = seal(self.key["n"], thread)
					store["replies"][entry["id"]] = seal(entry["key"], dict(answer, history=thread))
					_write(STORE, store, sha, "Reply to feedback")
					return thread

				def done(thread):
					entry["thread"] = thread
					window.show_conversation()
					dialog.EndModal(wx.ID_OK)
					say_after_close(_("Reply sent successfully!"))

				say(_("Sending."))
				_task(work, done, dialog)

		show_modal(ReplyDialog(window, _("Reply to {user}").format(user=entry["user"])))

	def delete(self, entry, window):
		if not entry or not confirm(
			window, _("Delete this feedback from {user}?").format(user=entry["user"]), _("Delete Feedback"), default_no=True,
		):
			return

		def work():
			store, sha = _store()
			store["feedback"] = [e for e in store["feedback"] if e["id"] != entry["id"]]
			store["replies"].pop(entry["id"], None)
			_write(STORE, store, sha, "Delete feedback")

		def done(_result):
			self.entries.remove(entry)
			self.fill()
			window.EndModal(wx.ID_OK)
			say_after_close(_("Deleted."))

		_task(work, done, window)


_random = random.SystemRandom()
E = 65537
SIZE = 256


def _probably_prime(n):
	for p in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47):
		if n % p == 0:
			return False
	d, r = n - 1, 0
	while not d & 1:
		d, r = d >> 1, r + 1
	for _round in range(40):
		x = pow(_random.randrange(2, n - 1), d, n)
		if x in (1, n - 1):
			continue
		for _step in range(r - 1):
			x = x * x % n
			if x == n - 1:
				break
		else:
			return False
	return True


def _prime():
	while True:
		n = _random.getrandbits(1024) | (3 << 1022) | 1
		if n % E != 1 and _probably_prime(n):
			return n


def new_key():
	p, q = _prime(), _prime()
	while p == q:
		q = _prime()
	return {"n": format(p * q, "x"), "d": format(pow(E, -1, (p - 1) * (q - 1)), "x")}


def _hash(data):
	return hashlib.sha256(data).digest()


def _stream(key, length):
	return b"".join(_hash(key + i.to_bytes(4, "big")) for i in range((length + 31) // 32))[:length]


def _xor(a, b):
	return bytes(x ^ y for x, y in zip(a, b))


def _mac(key, data):
	key = key.ljust(64, b"\0")
	return _hash(bytes(x ^ 0x5c for x in key) + _hash(bytes(x ^ 0x36 for x in key) + data))


def seal(public_n, value):
	plain = json.dumps(value, ensure_ascii=False).encode("utf-8")
	keys, seed = os.urandom(64), os.urandom(32)
	block = _hash(b"") + b"\0" * (SIZE - len(keys) - 2 * 32 - 2) + b"\1" + keys
	block = _xor(block, _stream(seed, len(block)))
	padded = b"\0" + _xor(seed, _stream(block, 32)) + block
	wrapped = pow(int.from_bytes(padded, "big"), E, int(public_n, 16)).to_bytes(SIZE, "big")
	body = _xor(plain, _stream(keys[:32], len(plain)))
	return base64.b64encode(wrapped + body + _mac(keys[32:], wrapped + body)).decode("ascii")


def unseal(key, text):
	raw = base64.b64decode("".join(str(text).split()), validate=True)
	if len(raw) < SIZE + 32:
		raise ValueError("too short")
	wrapped, body, tag = raw[:SIZE], raw[SIZE:-32], raw[-32:]
	number = pow(int.from_bytes(wrapped, "big"), int(key["d"], 16), int(key["n"], 16))
	padded = number.to_bytes(SIZE, "big")
	block = padded[33:]
	seed = _xor(padded[1:33], _stream(block, 32))
	block = _xor(block, _stream(seed, len(block)))
	keys = block[-64:]
	if padded[0] or block[:32] != _hash(b"") or _mac(keys[32:], wrapped + body) != tag:
		raise ValueError("cannot open")
	return json.loads(_xor(body, _stream(keys[:32], len(body))).decode("utf-8"))


_lock = threading.Lock()
_checking = threading.Lock()
SORTS = [
	("name", _("Name (Ascending)")), ("za", _("Name (Descending)")),
	("most", _("Most downloads")), ("least", _("Least downloads")),
	("new", _("Most new downloads")), ("new_least", _("Least new downloads")),
	("recent", _("New release first")), ("oldest", _("Old release first")),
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
	if order == "oldest":
		return sorted(repos, key=lambda r: (data[r].get("releases") or [{}])[0].get("date") or "9")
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
	local = when.astimezone()
	clock = local.strftime("%I:%M %p").lstrip("0")
	return f"{local:%Y / %m / %d} {clock} ({_ago(age)})"


def _release_lines(release):
	kind = _("pre-release") if release.get("pre") else _("stable release")
	lines = [f"{release['tag']}: {kind}.", _("Description:")]
	lines.append(release.get("body", "").replace("\r\n", "\n").strip() or _("No description."))
	if release.get("date"):
		lines.append(_("Released: {value}").format(value=_released(release)))
	lines.append(_("Downloads: {value}").format(value=_count(release)))
	return lines


def _details_text(repo, info):
	releases = info.get("releases", [])
	total = str(info.get("total", 0))
	if len(releases) > 1:
		total += " (" + " + ".join(str(_count(r)) for r in reversed(releases)) + ")"
	lines = [
		_("Repository name: {value}").format(value=repo.split("/")[-1]),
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
	res = cached_get(f"/repos/{repo}/releases", params={"per_page": 100})
	if not res.ok:
		return res.message
	releases = [
		{
			"tag": r.get("tag_name", ""), "body": r.get("body") or "", "date": r.get("published_at") or "", "pre": bool(r.get("prerelease")),
			"files": [(a["name"], a["download_count"]) for a in r.get("assets", [])],
		}
		for r in res.data if not r.get("draft")
	]
	total = sum(n for r in releases for _name, n in r["files"])
	return {"total": total, "latest": releases[0]["tag"] if releases else "", "releases": releases, "fetched": time.time()}


def check_all(manual=False):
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
			new["checked"] = time.time()
		change(repo, **new)
	if news:
		from .notify import alert_sound
		alert_sound()
		if manual:
			say(". ".join(news))
		else:
			from .notify import say_new
			say_new(". ".join(news))
	elif manual:
		say(_("No new downloads."))


class CountsWatcher:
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
				if seconds and has_token() and load():
					check_all()
			except Exception:
				log.error("GitHub for NVDA: download check failed", exc_info=True)
				seconds = 3600
			self.wake.wait(seconds or None)


counts_watcher = CountsWatcher()


class DownloadsDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("Repository Monitor"), (600, 440))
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
		self.listbox.Set(lines or [_("No repositories.")])
		self.listbox.SetSelection(max(0, min(index, len(lines) - 1)))

	def selected(self):
		index = self.listbox.GetSelection()
		if not 0 <= index < len(self.repos):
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
		if releases is not None and all("body" in release for release in releases):
			show()
			return
		say(_("Getting details."))
		self.run(lambda: fetch(repo), done)


def show_downloads(parent):
	show_modal(DownloadsDialog(parent))


KINDS = [
	("stars", _("Someone stars a repository")), ("unstars", _("Someone removes a star")),
	("downloads", _("Someone downloads a release")), ("issues", _("Someone opens an issue")),
	("closed", _("Someone closes, reopens or merges an issue or pull request")),
	("comments", _("Someone comments on an issue")), ("pulls", _("Someone opens a pull request")),
	("reviews", _("Someone reviews a pull request")), ("forks", _("Someone forks a repository")),
	("watchers", _("Someone starts watching a repository")), ("followers", _("Someone follows you")),
	("unfollows", _("Someone unfollows you")), ("releases", _("Someone publishes a release")),
	("pushes", _("Someone pushes commits")), ("members", _("A collaborator is added")),
	("unwatches", _("Someone stops watching a repository")), ("reviewcomments", _("Someone comments on changed code")),
	("commitcomments", _("Someone comments on a commit")), ("branches", _("A branch or tag is created or deleted")),
	("wiki", _("Someone edits a wiki")), ("public", _("A repository is made public")),
]
LISTS = {"unstars": "stargazers", "watchers": "subscribers", "unwatches": "subscribers"}
MAX_REPOS = 30


def wanted():
	return {k for k in str(get_pref("activityKinds")).split(",") if k}


def _activity_path():
	return os.path.join(config_dir(), "activity.json")


def describe(event, repo, me):
	who = (event.get("actor") or {}).get("login", "")
	if not who or who.lower() == me.lower():
		return None
	payload = event.get("payload") or {}
	if (payload.get("issue") or {}).get("title") == "[Feedback]":
		return None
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
	if what in ("IssuesEvent", "PullRequestEvent") and action in ("closed", "reopened", "merged"):
		if (payload.get("pull_request") or {}).get("merged"):
			action = "merged"
		word = {"closed": _("closed"), "reopened": _("reopened"), "merged": _("merged")}[action]
		return "closed", _("{who} {word} number {number} in {repo}").format(word=word, **values)
	if what == "PullRequestReviewEvent":
		return "reviews", _("{who} reviewed pull request {number} in {repo}").format(**values)
	if what == "ReleaseEvent":
		return "releases", _("{who} published a release in {repo}").format(**values)
	if what == "PushEvent":
		return "pushes", _("{who} pushed to {repo}").format(**values)
	if what == "PullRequestReviewCommentEvent":
		return "reviewcomments", _("{who} commented on code in pull request {number} in {repo}").format(**values)
	if what == "CommitCommentEvent":
		return "commitcomments", _("{who} commented on a commit in {repo}").format(**values)
	if what in ("CreateEvent", "DeleteEvent") and payload.get("ref_type") in ("branch", "tag"):
		word = _("created") if what == "CreateEvent" else _("deleted")
		return "branches", _("{who} {word} {type} {name} in {repo}").format(
			word=word, type=payload["ref_type"], name=payload.get("ref", ""), **values)
	if what == "GollumEvent":
		return "wiki", _("{who} edited the wiki of {repo}").format(**values)
	if what == "PublicEvent":
		return "public", _("{repo} was made public").format(**values)
	if what == "MemberEvent":
		return "members", _("A collaborator was added to {repo}").format(**values)
	return None


def _everyone(url):
	names = []
	for page in range(1, 11):
		res = cached_get(url, params={"per_page": 100, "page": page})
		if not res.ok:
			return None
		names += [u["login"] for u in res.data]
		if len(res.data) < 100:
			break
	return names


def _changes(known, key, names):
	if names is None:
		return [], []
	old = known.get(key)
	known[key] = names
	if old is None:
		return [], []
	return [n for n in names if n not in old], [n for n in old if n not in names]


def check_activity(state):
	kinds, news = wanted(), []
	user = cached_get("/user")
	if not user.ok:
		return news
	me = user.data["login"]
	if state.get("user") != me:
		state.clear()
		state["user"] = me
	if kinds & {"followers", "unfollows"}:
		added, removed = _changes(state, "all_followers", _everyone("/user/followers"))
		if "followers" in kinds:
			news += [_("{who} follows you").format(who=n) for n in added]
		if "unfollows" in kinds:
			news += [_("{who} unfollowed you").format(who=n) for n in removed]
	if not kinds - {"followers", "unfollows"}:
		return news
	repos = cached_get("/user/repos", params={"affiliation": "owner", "sort": "pushed", "per_page": MAX_REPOS})
	if not repos.ok:
		return news
	counted = {r.lower() for r in load()} if get_pref("downloadCheckSeconds") else set()
	for repo in repos.data:
		name = repo["full_name"]
		known = state.setdefault("repos", {}).setdefault(name, {})
		if kinds - {"followers", "unfollows", "downloads", "unstars", "watchers", "unwatches"}:
			res = cached_get(f"/repos/{name}/events", params={"per_page": 30})
			if res.ok:
				newest = max((int(e["id"]) for e in res.data), default=0)
				if "event" in known:
					for event in reversed(res.data):
						found = describe(event, name, me) if int(event["id"]) > known["event"] else None
						if found and found[0] in kinds:
							news.append(found[1])
				known["event"] = max(newest, known.get("event", 0))
		for endpoint in ("stargazers", "subscribers"):
			chosen = [kind for kind, where in LISTS.items() if where == endpoint and kind in kinds]
			if not chosen:
				known.pop(endpoint, None)
				continue
			added, removed = _changes(known, endpoint, _everyone(f"/repos/{name}/{endpoint}"))
			if "unstars" in chosen:
				news += [_("{who} removed the star from {repo}").format(who=n, repo=name) for n in removed if n != me]
			if "watchers" in chosen:
				news += [_("{who} is now watching {repo}").format(who=n, repo=name) for n in added if n != me]
			if "unwatches" in chosen:
				news += [_("{who} stopped watching {repo}").format(who=n, repo=name) for n in removed if n != me]
		if "downloads" in kinds:
			res = cached_get(f"/repos/{name}/releases", params={"per_page": 100})
			if res.ok:
				total = sum(x["download_count"] for r in res.data for x in r.get("assets", []))
				if "downloads" in known and total > known["downloads"] and name.lower() not in counted:
					news.append(_("{repo}: {count} new downloads").format(repo=name, count=total - known["downloads"]))
				known["downloads"] = total
		else:
			known.pop("downloads", None)
	return news


class ActivityWatcher:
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
			seconds = 60
			try:
				seconds = get_pref("activitySeconds")
				if seconds and wanted() and has_token():
					try:
						with open(_activity_path(), encoding="utf-8") as f:
							state = json.load(f)
					except (OSError, ValueError):
						state = {}
					news = check_activity(state)
					with open(_activity_path(), "w", encoding="utf-8") as f:
						json.dump(state, f)
					if news and not self.stopping:
						alert_sound()
						more = len(news) - 5
						say_new(". ".join(news[:5]) + (". " + _("And {count} more.").format(count=more) if more > 0 else ""))
			except Exception:
				log.error("GitHub for NVDA: activity check failed", exc_info=True)
			self.wake.wait(seconds or None)


activity_watcher = ActivityWatcher()


def _retranslate():
	SIZES[:] = [(_("Normal"), 1.0), (_("Large"), 1.4), (_("Very large"), 1.9)]
	COLOURS[:] = [
	(_("Default"), None), (_("Red"), "#B00020"), (_("Green"), "#0B6B0B"), (_("Blue"), "#0B3D91"),
	(_("Orange"), "#A35200"), (_("Purple"), "#5B148C"), (_("White"), "#FFFFFF"),
]
	BACKGROUNDS[:] = [
	(_("Default"), None), (_("Light yellow"), "#FFF8C4"), (_("Light blue"), "#E3F0FF"),
	(_("Light green"), "#E4F7E4"), (_("Black"), "#000000"),
]
	SORTS[:] = [
	("name", _("Name (Ascending)")), ("za", _("Name (Descending)")),
	("most", _("Most downloads")), ("least", _("Least downloads")),
	("new", _("Most new downloads")), ("new_least", _("Least new downloads")),
	("recent", _("New release first")), ("oldest", _("Old release first")),
]
	KINDS[:] = [
	("stars", _("Someone stars a repository")), ("unstars", _("Someone removes a star")),
	("downloads", _("Someone downloads a release")), ("issues", _("Someone opens an issue")),
	("closed", _("Someone closes, reopens or merges an issue or pull request")),
	("comments", _("Someone comments on an issue")), ("pulls", _("Someone opens a pull request")),
	("reviews", _("Someone reviews a pull request")), ("forks", _("Someone forks a repository")),
	("watchers", _("Someone starts watching a repository")), ("followers", _("Someone follows you")),
	("unfollows", _("Someone unfollows you")), ("releases", _("Someone publishes a release")),
	("pushes", _("Someone pushes commits")), ("members", _("A collaborator is added")),
	("unwatches", _("Someone stops watching a repository")), ("reviewcomments", _("Someone comments on changed code")),
	("commitcomments", _("Someone comments on a commit")), ("branches", _("A branch or tag is created or deleted")),
	("wiki", _("Someone edits a wiki")), ("public", _("A repository is made public")),
]


_retranslators.append(_retranslate)
