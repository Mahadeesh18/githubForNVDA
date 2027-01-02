import addonHandler
import ctypes
import gui
import nvwave
import os
import re
import shutil
import threading
import time
import urllib.request
import urllib.parse
import urllib.error
import ssl
import json
import ui
import uuid
import wave
import wx

from .core import trace
from concurrent.futures import ThreadPoolExecutor
from ctypes import POINTER, byref, c_longlong, c_ubyte, c_uint32, c_void_p, c_wchar_p
from datetime import datetime, timedelta, timezone
from gui import guiHelper
from gui.settingsDialogs import SettingsPanel
from logHandler import log
from .core import (
	say_after_close,
	AccessibleDialog,
	ask_form,
	config_dir,
	confirm,
	confirm_typed,
	copy_to_clipboard,
	delete_token,
	escape_label,
	forget_identity,
	format_date,
	get_clipboard_text,
	get_pref,
	gh,
	has_token,
	inform,
	items_per_page,
	load_token,
	NOTIFICATION_FILTER_ALL,
	NOTIFICATION_FILTER_DIRECT,
	NOTIFICATION_INTERVALS,
	notification_seconds,
	open_url,
	PAD,
	PagedListDialog,
	parse_github_link,
	prompt_text,
	repo_from_api_url,
	Result,
	run_async,
	save_token,
	say,
	set_pref,
	show_modal,
	TextViewDialog,
	apply_access_keys,
	current_login,
	format_datetime,
	FormDialog,
	gh_paged,
	last_page,
	local_fetch,
	make_label,
	run_parallel,
)
from .repos import (
	open_link,
	show_bookmarks,
	show_my_repos,
	show_conversation,
	show_my_work,
	q,
	toggle_bookmark,
)


addonHandler.initTranslation()

from .core import _, LANGUAGES, chosen_language, save_language, apply_language, diary, open_log_folder, trace_lines


def reasons():
	return {
		"assign": _("assigned to you"), "author": _("you created it"), "comment": _("new comment"),
		"mention": _("you were mentioned"), "review_requested": _("review requested"),
		"subscribed": _("you are watching"), "team_mention": _("your team was mentioned"),
		"state_change": _("state changed"), "ci_activity": _("CI activity"),
		"security_alert": _("security alert"), "manual": _("you subscribed"),
		"approval_requested": _("approval requested"),
	}


def notification_label(n):
	subject = n.get("subject") or {}
	state = _("unread") if n.get("unread") else _("read")
	return _("{repo}: {title}, {type}, {reason}, {state}, {date}").format(
		repo=(n.get("repository") or {}).get("full_name", ""), title=subject.get("title", ""),
		type=subject.get("type", ""), reason=reasons().get(n.get("reason"), n.get("reason", "")),
		state=state, date=format_date(n.get("updated_at")),
	)


def subject_number(url):
	match = re.search(r"/(?:issues|pulls)/(\d+)$", url or "")
	return int(match.group(1)) if match else None


def html_url(n):
	repo = (n.get("repository") or {}).get("html_url", "https://github.com/notifications")
	url = (n.get("subject") or {}).get("url") or ""
	match = re.search(r"/repos/([^/]+/[^/]+)/(issues|pulls|commits|releases)/([^/]+)$", url)
	if not match:
		return repo
	full, kind, ident = match.groups()
	if kind == "releases":
		return f"{repo}/releases"
	kind = {"issues": "issues", "pulls": "pull", "commits": "commit"}[kind]
	return f"https://github.com/{full}/{kind}/{ident}"


def count_unread():
	res = gh("GET", "/notifications", params={"per_page": 50}, retries=1, timeout=15)
	if not res.ok or not isinstance(res.data, list):
		return res
	return len(res.data), res.has_next


def unread_message(count, more=False):
	if count == 0:
		return _("You have no unread GitHub notifications.")
	if count == 1 and not more:
		return _("You have 1 unread GitHub notification.")
	if more:
		return _("You have {count} or more unread GitHub notifications.").format(count=count)
	return _("You have {count} unread GitHub notifications.").format(count=count)


def announce_unread():

	def done(res):
		if hasattr(res, "ok"):
			say(_("Could not check notifications.") + " " + res.message)
			return
		say(unread_message(*res))

	run_async(count_unread, done)


def open_notification(dialog, n):
	subject = n.get("subject") or {}
	number = subject_number(subject.get("url"))
	full = (n.get("repository") or {}).get("full_name") or repo_from_api_url(subject.get("url"))
	if number and subject.get("type") in ("Issue", "PullRequest") and full:
		show_conversation(dialog, full, number, subject.get("type") == "PullRequest", n.get("id"))
		dialog.reload()
	elif subject.get("type") == "Commit" and full and subject.get("url"):
		from .repos import show_commit
		show_commit(dialog, full, subject["url"].rsplit("/", 1)[-1])
	else:
		open_url(html_url(n))


def show_notifications(parent):
	def fetch(page, selections):
		params = {"per_page": items_per_page(), "page": page}
		if selections[0] == 1:
			params["all"] = "true"
		elif selections[0] == 2:
			params["participating"] = "true"
		return gh("GET", "/notifications", params=params)

	def mark_read(dlg, n):
		def done(res):
			if res.ok:
				ui.message(_("Marked as read."))
				dlg.reload()
			else:
				ui.message(_("Could not mark as read.") + " " + res.message)

		dlg.run(lambda: gh("PATCH", f"/notifications/threads/{n['id']}"), done)

	def mark_done(dlg, n):
		def done(res):
			if res.ok:
				ui.message(_("Marked as done."))
				dlg.forget(n)
				dlg.reload()
			else:
				ui.message(_("Could not mark as done.") + " " + res.message)

		dlg.run(lambda: gh("DELETE", f"/notifications/threads/{n['id']}"), done)

	def mute(dlg, n):
		def done(res):
			if res.ok:
				ui.message(_("Muted. You will not be notified about this thread again."))
				dlg.reload()
			else:
				ui.message(_("Could not mute it.") + " " + res.message)

		def work():
			muted = gh("PUT", f"/notifications/threads/{n['id']}/subscription", body={"ignored": True})
			if not muted.ok:
				return muted
			return gh("DELETE", f"/notifications/threads/{n['id']}")

		dlg.run(work, done)

	def mark_all(dlg, _item):
		if not confirm(dlg, _("Mark all notifications as read?"), _("Mark All Read"), yes=_("Mark All as Read")):
			return
		now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

		def done(res):
			if res.ok:
				ui.message(_("All notifications marked as read."))
				dlg.reload()
			else:
				ui.message(_("Could not mark all as read.") + " " + res.message)

		dlg.run(lambda: gh("PUT", "/notifications", body={"last_read_at": now}), done)

	actions = [
		(_("&View"), open_notification),
		(_("Mark as &Read"), mark_read),
		(_("Mark as &Done"), mark_done),
		(_("&Mute Thread"), mute),
		(_("Mark &All as Read"), mark_all, False),
		(_("Open in &Browser"), lambda d, n: open_url(html_url(n))),
		(_("Copy Lin&k"), lambda d, n: copy_to_clipboard(html_url(n), _("Link copied."))),
	]
	show_modal(PagedListDialog(
		parent, _("Notifications"), fetch, notification_label, actions, empty=_("No notifications here. To see the ones you have already read, choose All under Show."),
		choices=[(_("&Show:"), [_("Unread only"), _("All"), _("Unread, involving me directly")])],
	))


_FIRST_DELAY_SECONDS = 1
_FAST_SECONDS = 60

DIRECT_REASONS = frozenset({
	"assign", "author", "mention", "review_requested", "team_mention", "approval_requested", "security_alert",
})


def summarize(items, details):
	count = len(items)
	if count == 0:
		return ""
	if details and count <= 3:
		parts = []
		for n in items:
			subject = n.get("subject") or {}
			repo = (n.get("repository") or {}).get("name") or repo_from_api_url(subject.get("url"))
			parts.append(f"{repo}: {subject.get('title', '')}")
		return _("New GitHub notification: {details}").format(details="; ".join(parts))
	if count == 1:
		return _("1 new GitHub notification")
	return _("{count} new GitHub notifications").format(count=count)


SOUNDS_DIR = os.path.join(os.path.dirname(__file__), "sounds")
NOTIFICATION_SOUND = os.path.join(SOUNDS_DIR, "GitHub Classic.wav")

SOUND_DEFAULT, SOUND_SPARE, SOUND_CUSTOM = "default", "spare", "custom"
SOUND_VICTORY = "victory"
SOUND_CHOICES = (
	(SOUND_DEFAULT, "GitHub Classic.wav"),
	(SOUND_SPARE, "GitHub Bright.wav"),
	(SOUND_VICTORY, "GitHub Victory.wav"),
	(SOUND_CUSTOM, None),
)


def sound_choice_labels():
	return [os.path.splitext(filename)[0] for _key, filename in SOUND_CHOICES if filename]


def usable_sound_file(path):
	path = (path or "").strip()
	return bool(path) and path.lower().endswith(".wav") and os.path.isfile(path)


def sound_path(choice=None, custom_file=None):
	choice = get_pref("notificationSound") if choice is None else choice
	custom_file = get_pref("notificationSoundFile") if custom_file is None else custom_file
	if choice == SOUND_CUSTOM and usable_sound_file(custom_file):
		return custom_file.strip()
	for name, filename in SOUND_CHOICES:
		if name == choice and filename:
			candidate = os.path.join(SOUNDS_DIR, filename)
			if os.path.isfile(candidate):
				return candidate
	return NOTIFICATION_SOUND


def play_notification_sound(choice=None, custom_file=None):
	path = sound_path(choice, custom_file)
	try:
		nvwave.playWaveFile(path, asynchronous=True)
	except Exception:
		log.debugWarning("GitHub for NVDA: notification sound failed", exc_info=True)
		if path != NOTIFICATION_SOUND:
			try:
				nvwave.playWaveFile(NOTIFICATION_SOUND, asynchronous=True)
			except Exception:
				log.debugWarning("GitHub for NVDA: default notification sound failed", exc_info=True)


def alert_sound():
	if get_pref("notificationBeep"):
		play_notification_sound()


def say_new(text):
	say(_("New Notification From githubForNVDA. {text}").format(text=text))


def newer_than(items, last_seen):
	fresh = [n for n in items if (n.get("updated_at") or "") > last_seen]
	return sorted(fresh, key=lambda n: n.get("updated_at") or "")


def new_since(items, seen):
	fresh = [n for n in items if n.get("id") is not None and seen.get(n["id"]) != n.get("updated_at")]
	return sorted(fresh, key=lambda n: n.get("updated_at") or "")


def matches_filter(notification, mode):
	return mode != NOTIFICATION_FILTER_DIRECT or notification.get("reason") in DIRECT_REASONS


class NotificationMonitor:

	def __init__(self):
		self._timer = None
		self._seen = {}
		self._primed = False
		self._lock = threading.Lock()
		self._failures = 0
		self._etag = None
		self._stopped = True
		self._generation = 0
		self._epoch = 0
		self._poll_hint = 0
		self._warned = False
		self.paused = False

	def reset(self):
		with self._lock:
			self._epoch += 1
			self._seen = {}
			self._primed = False
			self._etag = None
			self._failures = 0
			self._poll_hint = 0
			self._warned = False

	def start(self):
		self.stop()
		if notification_seconds() <= 0 or not has_token():
			return
		self._stopped = False
		self._generation += 1
		self._schedule(_FIRST_DELAY_SECONDS, self._generation)

	def stop(self):
		self._stopped = True
		self._generation += 1
		timer, self._timer = self._timer, None
		if timer is not None:
			try:
				timer.cancel()
			except Exception:
				log.debugWarning("GitHub for NVDA: stopping the monitor timer failed", exc_info=True)

	@property
	def running(self):
		return not self._stopped

	def toggle_pause(self):
		self.paused = not self.paused
		return self.paused

	def _schedule(self, seconds, generation):
		if self._stopped or generation != self._generation:
			return
		timer = threading.Timer(seconds, self._tick, args=(generation,))
		timer.daemon = True
		self._timer = timer
		timer.start()

	def _interval_seconds(self):
		base = max(5, notification_seconds())
		if base >= _FAST_SECONDS:
			base = max(base, self._poll_hint)
		backoff = 2 ** min(max(self._failures - 1, 0), 3)
		return min(base * backoff, 3600)

	def _tick(self, generation):
		if self._stopped or generation != self._generation:
			return
		try:
			self.check()
		except Exception:
			log.error("GitHub for NVDA: notification check failed", exc_info=True)
		finally:
			self._schedule(self._interval_seconds(), generation)

	def check_now(self):
		run_async(lambda: self.check(manual=True))

	def check(self, manual=False):
		if not has_token():
			if manual:
				say(_("Set your GitHub token first."))
			return
		with self._lock:
			generation, epoch = self._generation, self._epoch
			etag = None if manual else self._etag
		headers = {"If-None-Match": etag} if etag else None
		res = gh("GET", "/notifications", params={"per_page": 50}, headers=headers, retries=0, timeout=12)
		problem = None
		with self._lock:
			if not manual and (self._stopped or generation != self._generation):
				return
			if epoch != self._epoch:
				return
			try:
				self._poll_hint = max(0, int((res.headers or {}).get("X-Poll-Interval") or 0))
			except (TypeError, ValueError):
				self._poll_hint = 0
			if res.code == 304:
				self._failures = 0
				return
			if not res.ok or not isinstance(res.data, list):
				limited = (
					res.code == 429 or str((res.headers or {}).get("X-RateLimit-Remaining", "")) == "0"
					or bool((res.headers or {}).get("Retry-After"))
				)
				if res.code in (401, 403, 404) and not limited:
					self._failures = 5
					if not self._warned or manual:
						self._warned = True
						problem = (
							_("GitHub for NVDA cannot read your notifications. Check that your token has the notifications permission.")
							if res.code != 401 else _("GitHub rejected your token, so notifications cannot be checked.")
						)
				else:
					self._failures += 1
					if manual:
						problem = _("Could not check notifications.") + " " + res.message
			else:
				self._failures = 0
				self._warned = False
				self._etag = (res.headers or {}).get("ETag")
				was_primed = self._primed
				fresh = new_since(res.data, self._seen) if was_primed else []
				self._seen = {n["id"]: n.get("updated_at") for n in res.data if n.get("id") is not None}
				self._primed = True
		if problem:
			say(problem)
			return
		if not isinstance(res.data, list) or not res.ok:
			return
		mode = get_pref("notificationFilter")
		wanted = [n for n in fresh if matches_filter(n, mode)]
		if manual:
			if not was_primed:
				say(unread_message(len(res.data), res.has_next))
			elif wanted:
				self._announce(wanted, force=True)
			else:
				say(_("No new GitHub notifications.") + " " + unread_message(len(res.data), res.has_next))
			return
		if was_primed and wanted:
			self._announce(wanted)

	def _announce(self, fresh, force=False):
		if self._stopped and not force:
			return
		if self.paused and not force:
			return
		if get_pref("notificationBeep"):
			play_notification_sound()
		say_new(summarize(fresh, get_pref("notificationDetails")))


monitor = NotificationMonitor()


def recommended_scopes():
	return {
		"repo": _("repositories, issues and pull requests"),
		"notifications": _("notifications"),
		"gist": _("gists"),
		"workflow": _("re-running workflows"),
		"delete_repo": _("deleting repositories"),
		"user:email": _("changing email visibility"),
		"user": _("profile settings, blocking users and public organization membership"),
		"write:public_key": _("SSH keys"),
		"write:gpg_key": _("GPG keys"),
		"admin:ssh_signing_key": _("SSH signing keys"),
		"codespace:secrets": _("Codespaces secrets"),
	}


def missing_scopes(scopes_header):
	if scopes_header is None:
		return None
	have = {x.strip() for x in scopes_header.split(",") if x.strip()}
	if "user" in have:
		have.add("user:email")
	for broad, narrow in (("admin:public_key", "write:public_key"), ("admin:gpg_key", "write:gpg_key")):
		if broad in have:
			have.add(narrow)
	return [f"{k} ({v})" for k, v in recommended_scopes().items() if k not in have]


def require_token(parent=None):
	token = load_token()
	if not token:
		inform(
			parent, _("Please set your GitHub Personal Access Token first, in NVDA Settings under GitHub for NVDA."),
			_("Token Required"),
		)
	return token


NEW_TOKEN_PAGE = (
	"https://github.com/settings/tokens/new?description=GitHub%20for%20NVDA"
	"&scopes=repo,notifications,gist,workflow,user,write:public_key,write:gpg_key,admin:ssh_signing_key,codespace:secrets"
)


def interval_label(seconds):
	if seconds == 0:
		return _("Off")
	if seconds < 60:
		return _("Every {seconds} seconds").format(seconds=seconds)
	if seconds == 60:
		return _("Every minute")
	if seconds == 3600:
		return _("Every hour")
	return _("Every {minutes} minutes").format(minutes=seconds // 60)


def nearest_interval(seconds):
	if seconds <= 0:
		return NOTIFICATION_INTERVALS[0]
	return min(NOTIFICATION_INTERVALS[1:], key=lambda choice: abs(choice - seconds))


SIGN_IN_CLIENT_ID = "Ov23liz2aHAdqTqx3td6"
SIGN_IN_SCOPES = (
	"repo delete_repo notifications gist workflow user write:public_key write:gpg_key "
	"admin:ssh_signing_key codespace:secrets read:org"
)


SIGN_IN_PAGE = "https://github.com/login/device"


class SignInProblem(Exception):
	pass


def sign_in_post(path, **values):
	"""A form posted to GitHub's sign in service, returning its JSON answer."""
	context = ssl.create_default_context()
	if hasattr(ssl, "VERIFY_X509_STRICT"):
		context.verify_flags &= ~ssl.VERIFY_X509_STRICT
	body = urllib.parse.urlencode(dict(values, client_id=SIGN_IN_CLIENT_ID)).encode("ascii")
	request = urllib.request.Request(
		"https://github.com/login/" + path, data=body,
		headers={"Accept": "application/json", "User-Agent": "githubForNVDA"})
	try:
		with urllib.request.urlopen(request, timeout=20, context=context) as response:
			answer = json.loads(response.read(65536).decode("utf-8"))
	except urllib.error.HTTPError as e:
		raise SignInProblem(_("GitHub answered with error {code}.").format(code=e.code))
	except (urllib.error.URLError, OSError) as e:
		raise SignInProblem(_("Could not reach GitHub: {reason}.").format(reason=getattr(e, "reason", e)))
	except ValueError:
		raise SignInProblem(_("GitHub sent an answer that could not be read."))
	if not isinstance(answer, dict):
		raise SignInProblem(_("GitHub sent an answer that could not be read."))
	return answer


def finish_sign_in(token):
	if not save_token(token):
		ui.message(_("The token could not be saved. See the NVDA log for details."))
		return False
	trace("signed in, finishing")
	diary("You signed in successfully.")
	try:
		forget_identity()
		monitor.reset()
		monitor.start()
		from .services import find_developer
		find_developer()
	except Exception:
		log.error("GitHub for NVDA: signed in, but background checks did not start", exc_info=True)
	return True


def start_sign_in(window, button, on_token):
	dialog = SignInDialog(window)
	try:
		show_modal(dialog)
	finally:
		dialog.stop()
	trace("sign in: window closed, signed in: %s" % bool(dialog.token))
	if dialog.token and finish_sign_in(dialog.token):
		on_token(dialog.token)
		say_after_close(_("Signed in successfully!"))


class LoginDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("Sign in to GitHub for NVDA"), resizable=False)
		self.signed_in = False
		sizer = wx.BoxSizer(wx.VERTICAL)
		self.choices = wx.ListBox(
			self, size=(420, 80), choices=[_("Sign in with GitHub"), _("Sign in with personal access token (recommended)")])
		self.choices.SetSelection(0)
		self.choices.enter_action = self.choose
		self.choices.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.choose())
		sizer.Add(self.choices, 0, wx.EXPAND | wx.ALL, 8)
		sizer.Add(wx.Button(self, wx.ID_CANCEL, _("E&xit")), 0, wx.ALL, 8)
		self.layout(sizer, fit=True, focus=self.choices)

	def choose(self):
		if self.choices.GetSelection() == 1:
			self.use_token()
		else:
			start_sign_in(self, self.choices, lambda token: self.succeed())

	def succeed(self):
		self.signed_in = True
		self.EndModal(wx.ID_OK)

	def use_token(self):
		dialog = TokenDialog(self)
		show_modal(dialog)
		if dialog.signed_in:
			self.succeed()


class TokenDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("Sign in with personal access token"), resizable=False)
		self.signed_in = False
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("Paste your personal access to&ken:")), 0, wx.ALL, 6)
		self.hidden = wx.TextCtrl(self, size=(420, -1), style=wx.TE_PASSWORD)
		sizer.Add(self.hidden, 0, wx.EXPAND | wx.ALL, 6)
		self.shown = wx.TextCtrl(self, size=(420, -1))
		sizer.Add(self.shown, 0, wx.EXPAND | wx.ALL, 6)
		self.shown.Hide()
		self.show = wx.CheckBox(self, label=_("&Show personal access token"))
		self.show.Bind(wx.EVT_CHECKBOX, lambda e: self.toggle())
		sizer.Add(self.show, 0, wx.ALL, 6)
		row = wx.BoxSizer(wx.VERTICAL)
		self.test = self.add_button(row, _("&Test personal access token"), lambda e: self.check(False))
		self.add_button(row, _("&Create new personal access token"), lambda e: open_url(NEW_TOKEN_PAGE))
		self.enter = self.add_button(row, _("Sign &in"), lambda e: self.check(True))
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.enter.SetDefault()
		self.layout(sizer, fit=True, focus=self.hidden)

	def box(self):
		return self.shown if self.show.GetValue() else self.hidden

	def toggle(self):
		new = self.box()
		old = self.hidden if new is self.shown else self.shown
		new.ChangeValue(old.GetValue())
		old.Hide()
		new.Show()
		self.Layout()
		self.Fit()

	def check(self, sign_in):
		token = self.box().GetValue().strip()
		if not token:
			ui.message(_("Paste your personal access token first."))
			self.box().SetFocus()
			return
		ui.message(_("Testing the token..."))
		self.test.Disable()
		self.enter.Disable()

		def done(res):
			self.test.Enable()
			self.enter.Enable()
			title = _("Sign in with personal access token")
			if res.ok and sign_in:
				if finish_sign_in(token):
					self.signed_in = True
					self.EndModal(wx.ID_OK)
					say_after_close(_("Signed in successfully!"))
				return
			if res.ok:
				data = res.data if isinstance(res.data, dict) else {}
				message = _("The token works. It belongs to {name}.").format(name=data.get("login", ""))
				missing = missing_scopes((res.headers or {}).get("X-OAuth-Scopes"))
				if missing:
					message += "\n\n" + _(
						"This token does not include these optional permissions, so some features may be unavailable: {list}."
					).format(list=", ".join(missing))
			elif res.code == 401:
				message = _("GitHub rejected this token. Please check it and try again.")
			else:
				message = _("The token test failed.") + " " + res.message
			wx.MessageBox(message, title, wx.OK | wx.ICON_INFORMATION, self)

		self.run(
			lambda: gh("GET", "/user", auth=False, headers={"Authorization": f"Bearer {token}"}, retries=1), done)


class SignInDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("Sign in with GitHub"), resizable=False)
		self.token = self.code = None
		self.url = SIGN_IN_PAGE
		self.stopped, self.wake = threading.Event(), threading.Event()
		self.asked = False
		sizer = wx.BoxSizer(wx.VERTICAL)
		self.view = wx.TextCtrl(
			self, value=_("Getting a code from GitHub..."), size=(520, 140), style=wx.TE_MULTILINE | wx.TE_READONLY)
		sizer.Add(self.view, 0, wx.EXPAND | wx.ALL, 10)
		row = wx.BoxSizer(wx.HORIZONTAL)
		self.copy = self.add_button(row, _("&Copy code and open GitHub"), lambda e: self.open_page())
		self.now = self.add_button(row, _("Sign &in"), lambda e: self.check_now())
		self.copy.Disable()
		self.now.Disable()
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.layout(sizer, fit=True, focus=self.view)
		threading.Thread(target=self._sign_in, name="githubForNVDAsignIn", daemon=True).start()

	def open_page(self):
		copy_to_clipboard(self.code, _("Code copied."))
		open_url(self.url)

	def check_now(self):
		ui.message(_("Checking with GitHub..."))
		self.asked = True
		self.wake.set()

	def stop(self):
		self.stopped.set()
		self.wake.set()

	def _close(self):
		if self.alive and not self.stopped.is_set():
			self.EndModal(wx.ID_OK)

	def _show_text(self, text, ready=False):
		if not self.alive or self.stopped.is_set():
			return
		self.view.SetValue(text)
		self.copy.Enable(ready)
		self.now.Enable(ready)
		if ready:
			self.copy.SetFocus()

	def _failed(self, reason):
		trace("sign in failed: %s" % reason)
		diary("Signing in did not work: %s" % reason, True)
		if not self.stopped.is_set():
			message = _("Signing in did not work: {reason} Press Back and try again.").format(reason=reason)
			wx.CallAfter(self._show_text, message)
			say(message)

	def _sign_in(self):
		try:
			self._run_device_flow()
		except SignInProblem as e:
			self._failed(str(e))
		except Exception as e:
			log.error("GitHub for NVDA: sign in failed", exc_info=True)
			self._failed("%s: %s." % (type(e).__name__, e))

	def _run_device_flow(self):
		trace("sign in: asking GitHub for a code")
		data = sign_in_post("device/code", scope=SIGN_IN_SCOPES)
		if "device_code" not in data:
			raise SignInProblem(str(data.get("error_description") or data.get("error") or _("GitHub sent no code.")))
		self.code = str(data["user_code"])
		self.url = str(data.get("verification_uri") or SIGN_IN_PAGE)
		device = data["device_code"]
		interval = float(data.get("interval") or 5)
		expires = time.time() + int(data.get("expires_in") or 900)
		trace("sign in: code received, waiting for you to authorize")
		text = _(
			"Your code is {code}\n\nPress Copy code and open GitHub, paste the code on the page, and choose "
			"Authorize. Then come back here. This window closes by itself.\n\n"
			"This code works for {minutes} minutes, until {time}."
		).format(
			code=self.code, minutes=int(data.get("expires_in") or 900) // 60,
			time=time.strftime("%I:%M %p", time.localtime(expires)).lstrip("0"))
		wx.CallAfter(self._show_text, text, True)
		say(_("Your code is {code}").format(code=" ".join(self.code)) + ". " + _("It works for {minutes} minutes.").format(
			minutes=int(data.get("expires_in") or 900) // 60))
		last = time.time()
		while not self.stopped.is_set():
			self.wake.wait(interval + 1)
			self.wake.clear()
			if self.stopped.wait(max(0.0, last + interval + 1 - time.time())):
				return
			if time.time() > expires:
				raise SignInProblem(_("The code has expired."))
			last = time.time()
			asked, self.asked = self.asked, False
			try:
				answer = sign_in_post(
					"oauth/access_token", device_code=device,
					grant_type="urn:ietf:params:oauth:grant-type:device_code")
			except SignInProblem as e:
				trace("sign in check: %s" % e)
				if asked:
					say(str(e))
				continue
			token, error = answer.get("access_token"), answer.get("error")
			trace("sign in check: %s" % ("token received" if token else error))
			if token:
				if not save_token(str(token)):
					raise SignInProblem(_("The token could not be saved."))
				self.token = str(token)
				wx.CallAfter(self._close)
				if not self.stopped.wait(4):
					say(_("Signed in successfully! Press Back to continue."))
				return
			if error == "slow_down":
				interval += 5
			elif error != "authorization_pending":
				raise SignInProblem(str(answer.get("error_description") or error or _("Unexpected answer from GitHub.")))
			if asked:
				say(_("GitHub says the code is not authorized yet. Enter the code and choose Authorize."))


class GitHubSettingsPanel(SettingsPanel):
	title = _("GitHub for NVDA")

	def makeSettings(self, settingsSizer):
		try:
			self._buildSettings(settingsSizer)
		except Exception as e:
			diary("The settings page could not be built completely (%s: %s).%s" % (type(e).__name__, e, trace_lines(e)), True)
			log.error("GitHub for NVDA: the settings page failed", exc_info=True)
			raise

	def _buildSettings(self, settingsSizer):
		helper = guiHelper.BoxSizerHelper(self, sizer=settingsSizer)
		self._makeTokenControls(settingsSizer, helper)
		choices = [interval_label(m) for m in NOTIFICATION_INTERVALS]
		self.interval = helper.addLabeledControl(_("Check for new &notifications in the background:"), wx.Choice, choices=choices)
		self.interval.SetSelection(NOTIFICATION_INTERVALS.index(nearest_interval(notification_seconds())))
		self.notifyFilter = helper.addLabeledControl(
			_("Background announcements &filter:"), wx.Choice,
			choices=[_("All new notifications"), _("Only notifications that involve me directly")],
		)
		self.notifyFilter.SetSelection(
			NOTIFICATION_FILTER_DIRECT if get_pref("notificationFilter") == NOTIFICATION_FILTER_DIRECT
			else NOTIFICATION_FILTER_ALL
		)
		self.details = helper.addItem(wx.CheckBox(self, label=_("Say what the new notifications are &about")))
		self.details.SetValue(bool(get_pref("notificationDetails")))
		self.beep = helper.addItem(wx.CheckBox(self, label=_("&Play a sound when there are new notifications")))
		self.beep.SetValue(bool(get_pref("notificationBeep")))
		self.beep.Bind(wx.EVT_CHECKBOX, lambda e: self._updateSoundControls())
		self.sound = helper.addLabeledControl(
			_("Notification so&und (press Space to hear it):"), wx.Choice, choices=[]
		)
		self.sound.Bind(wx.EVT_KEY_DOWN, self.onSoundKey)
		self.addSound = wx.Button(self, label=_("Add your own message sou&nd"))
		self.addSound.Bind(wx.EVT_BUTTON, self.onAddSound)
		helper.addItem(self.addSound)
		saved = get_pref("notificationSound")
		self.soundPath = str(get_pref("notificationSoundFile") or "").strip()
		self._fillSounds(saved)
		self.sound.Bind(wx.EVT_CHOICE, lambda e: self._updateSoundControls())
		self._updateSoundControls()
		self.markRead = helper.addItem(wx.CheckBox(self, label=_("&Mark a notification as read when I open it")))
		self.markRead.SetValue(bool(get_pref("markReadOnView")))
		self.wrap = helper.addItem(wx.CheckBox(self, label=_("&Wrap long lines when viewing files")))
		self.wrap.SetValue(bool(get_pref("wrapFileText")))
		self.askCommit = helper.addItem(wx.CheckBox(self, label=_("&Ask me for a commit message when I change files")))
		self.askCommit.SetValue(bool(get_pref("askCommitMessage")))
		self.uploadBeep = helper.addItem(wx.CheckBox(self, label=_("Play a &rising beep while files upload")))
		self.uploadBeep.SetValue(bool(get_pref("uploadProgressBeep")))
		self.folder = helper.addLabeledControl(_("&Download folder (empty means your Downloads folder):"), wx.TextCtrl)
		self.folder.SetValue(str(get_pref("downloadFolder") or ""))
		browse = wx.Button(self, label=_("&Browse for folder..."))
		browse.Bind(wx.EVT_BUTTON, self.onBrowse)
		helper.addItem(browse)
		self._makeDownloadControls(helper)

	def _makeDownloadControls(self, helper):
		from .services import SORTS
		self.downloadSort = helper.addLabeledControl(
			_("Sort Repository Monitor by:"), wx.Choice, choices=[label for _key, label in SORTS]
		)
		keys = [key for key, _label in SORTS]
		saved = get_pref("downloadSort")
		self.downloadSort.SetSelection(keys.index(saved) if saved in keys else 0)
		self.downloadEvery = helper.addLabeledControl(
			_("Check Repository Monitor in the background every:"), wx.Choice,
			choices=[interval_label(s) for s in NOTIFICATION_INTERVALS],
		)
		self.downloadEvery.SetSelection(NOTIFICATION_INTERVALS.index(nearest_interval(get_pref("downloadCheckSeconds"))))
		from gui import nvdaControls
		from .services import KINDS, wanted
		self.activityKinds = helper.addLabeledControl(
			_("Notify me when (check the ones you want):"), nvdaControls.CustomCheckListBox,
			choices=[label for _key, label in KINDS],
		)
		chosen = wanted()
		self.activityKinds.CheckedItems = [i for i, (key, _label) in enumerate(KINDS) if key in chosen]
		self.activityKinds.SetSelection(0)
		self.activityEvery = helper.addLabeledControl(
			_("Look for new activity every:"), wx.Choice, choices=[interval_label(s) for s in NOTIFICATION_INTERVALS]
		)
		self.activityEvery.SetSelection(NOTIFICATION_INTERVALS.index(nearest_interval(get_pref("activitySeconds"))))
		self.delivery = helper.addLabeledControl(
			_("Show developer notifications:"), wx.Choice,
			choices=[_("When NVDA starts, without opening the add-on"), _("When I open GitHub for NVDA")])
		self.delivery.SetSelection(1 if get_pref("developerDelivery") == "open" else 0)
		self.language = helper.addLabeledControl(
			_("Select &UI language:"), wx.Choice, choices=[name for _code, name in LANGUAGES])
		codes = [code for code, _name in LANGUAGES]
		chosen = chosen_language()
		self.language.SetSelection(codes.index(chosen) if chosen in codes else 0)
		self.detailedLog = helper.addItem(wx.CheckBox(self, label=_("Write GitHub for NVDA log files")))
		self.detailedLog.SetValue(bool(get_pref("detailedLogOn")))
		self.openLogs = wx.Button(self, label=_("Open the lo&g folder"))
		self.openLogs.Bind(wx.EVT_BUTTON, lambda e: open_log_folder())
		helper.addItem(self.openLogs)
		self.openLogs.Show(self.detailedLog.GetValue())
		self.detailedLog.Bind(wx.EVT_CHECKBOX, self.onLogBox)
		self.autoUpdate = helper.addItem(wx.CheckBox(self, label=_("Automatically check for updates on NVDA startup")))
		self.autoUpdate.SetValue(bool(get_pref("autoUpdate")))
		update = wx.Button(self, label=_("Check for updates"))
		update.Bind(wx.EVT_BUTTON, self.onCheckUpdate)
		helper.addItem(update)

	def onCheckUpdate(self, event):
		from . import services as updater
		ui.message(_("Checking for updates."))
		updater.check_update(manual=True)

	def _saveDownloadControls(self):
		from .services import SORTS, counts_watcher as watcher
		set_pref("downloadSort", SORTS[max(0, self.downloadSort.GetSelection())][0])
		every = NOTIFICATION_INTERVALS[max(0, self.downloadEvery.GetSelection())]
		if every != get_pref("downloadCheckSeconds"):
			set_pref("downloadCheckSeconds", every)
			watcher.wake.set()
		set_pref("autoUpdate", self.autoUpdate.GetValue())
		set_pref("developerDelivery", "open" if self.delivery.GetSelection() == 1 else "startup")
		code = LANGUAGES[max(0, self.language.GetSelection())][0]
		if code != chosen_language():
			save_language(code)
			apply_language()
			ui.message(_("Language changed."))
		set_pref("detailedLogOn", self.detailedLog.GetValue())
		from .services import KINDS, activity_watcher as activity
		kinds = ",".join(KINDS[i][0] for i in self.activityKinds.CheckedItems)
		seconds = NOTIFICATION_INTERVALS[max(0, self.activityEvery.GetSelection())]
		if (kinds, seconds) != (get_pref("activityKinds"), get_pref("activitySeconds")):
			set_pref("activityKinds", kinds)
			set_pref("activitySeconds", seconds)
			activity.wake.set()

	def _fillSounds(self, selected):
		entries = [(os.path.splitext(filename)[0], key) for key, filename in SOUND_CHOICES if filename]
		if usable_sound_file(self.soundPath):
			entries.append((os.path.splitext(os.path.basename(self.soundPath))[0], SOUND_CUSTOM))
		entries.sort(key=lambda entry: entry[0].casefold())
		self.soundKeys = [key for _label, key in entries]
		self.sound.Set([label for label, _key in entries])
		chosen = selected if selected in self.soundKeys else SOUND_DEFAULT
		self.sound.SetSelection(self.soundKeys.index(chosen))

	def _soundChoice(self):
		return self.soundKeys[max(0, self.sound.GetSelection())]

	def _updateSoundControls(self):
		on = self.beep.GetValue()
		self.sound.Enable(on)
		self.addSound.Enable(on)

	def onAddSound(self, event):
		with wx.FileDialog(
			self, _("Choose a sound"),
			wildcard=_("Audio files") + "|*.wav;*.mp3;*.m4a;*.aac;*.wma;*.flac|" + _("All files") + "|*.*",
			style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
		) as dialog:
			if dialog.ShowModal() != wx.ID_OK:
				return
			source = dialog.GetPath()
		folder = os.path.join(config_dir(), "sounds")
		name = os.path.splitext(os.path.basename(source))[0] + ".wav"
		target = os.path.join(folder, name)

		def work():
			try:
				os.makedirs(folder, exist_ok=True)
				temp = target + ".tmp"
				if source.lower().endswith(".wav") and usable_sound_file(source):
					shutil.copyfile(source, temp)
				else:
					to_wav(source, temp)
				os.replace(temp, target)
			except Exception as e:
				log.error("GitHub for NVDA: could not add the sound", exc_info=True)
				return str(e) or type(e).__name__
			return None

		def done(problem):
			if not self:
				return
			if problem:
				ui.message(_("This file could not be turned into a WAV sound.") + " " + str(problem))
				return
			self.soundPath = target
			self._fillSounds(SOUND_CUSTOM)
			self._updateSoundControls()
			ui.message(_("Sound added. Press OK to keep it."))
			play_notification_sound(SOUND_CUSTOM, target)

		ui.message(_("Adding the sound."))
		run_async(work, done)

	def onSoundKey(self, event):
		if event.GetKeyCode() == wx.WXK_SPACE and not event.HasModifiers():
			self.onPreviewSound(event)
		else:
			event.Skip()

	def onPreviewSound(self, event):
		play_notification_sound(self._soundChoice(), self.soundPath)

	def _makeTokenControls(self, settingsSizer, helper):
		self._savedToken = load_token()
		token = self._savedToken
		self.tokenLabel = wx.StaticText(self, label=_("Or paste your personal access to&ken:"))
		self.tokenHidden = wx.TextCtrl(self, value=token, style=wx.TE_PASSWORD)
		self.tokenShown = wx.TextCtrl(self, value=token)
		self.tokenHidden.SetMinSize((360, -1))
		self.tokenShown.SetMinSize((360, -1))
		self.tokenShown.Hide()
		self.tokenHidden.Bind(wx.EVT_TEXT, self._onTokenText)
		self.tokenShown.Bind(wx.EVT_TEXT, self._onTokenText)
		helper.addItem(self.tokenLabel)
		self._tokenBoxes = wx.BoxSizer(wx.VERTICAL)
		self._tokenBoxes.Add(self.tokenHidden, 0, wx.EXPAND)
		self._tokenBoxes.Add(self.tokenShown, 0, wx.EXPAND)
		self._tokenBoxes.Hide(self.tokenShown)
		helper.addItem(self._tokenBoxes)
		self.showToken = helper.addItem(wx.CheckBox(self, label=_("&Show personal access token")))
		self.showToken.Bind(wx.EVT_CHECKBOX, self.onShowToken)

		def button(row, label, handler):
			control = wx.Button(self, label=label)
			control.Bind(wx.EVT_BUTTON, handler)
			row.Add(control, 0, wx.RIGHT, 8)
			return control

		row = wx.BoxSizer(wx.HORIZONTAL)
		self.testToken = button(row, _("&Test personal access token"), self.onTestToken)
		self.signOut = button(row, _("Sign ou&t"), self.onSignOut)
		self.signOut.Enable(bool(token))
		helper.addItem(row)
		row = wx.BoxSizer(wx.HORIZONTAL)
		self.createToken = button(row, _("&Create new personal access token"), lambda e: open_url(NEW_TOKEN_PAGE))
		self.signIn = button(row, _("Sign in with GitH&ub"), self.onSignIn)
		helper.addItem(row)
		row = wx.BoxSizer(wx.HORIZONTAL)
		button(row, _("Allow access to or&ganizations (opens GitHub)"), lambda e: open_url(
			"https://github.com/settings/connections/applications/" + SIGN_IN_CLIENT_ID))
		helper.addItem(row)

	def onLogBox(self, event):
		self.openLogs.Show(self.detailedLog.GetValue())
		self.Layout()
		parent = self.GetParent()
		if parent:
			parent.Layout()

	def _applyToken(self, token):
		self.tokenHidden.ChangeValue(token)
		self.tokenShown.ChangeValue(token)
		self._saveToken()
		self.signOut.Enable(bool(self._savedToken))
		from .services import find_developer
		find_developer()
		if self._savedToken:
			monitor.start()

	def onSignIn(self, event):
		start_sign_in(self, self.signIn, self._showSignedIn)

	def _showSignedIn(self, token):
		self._savedToken = token
		self.tokenHidden.ChangeValue(token)
		self.tokenShown.ChangeValue(token)
		self.signOut.Enable()

	def onSignOut(self, event):
		if not confirm(self, _("Sign out? The saved token is removed from this computer."), _("Sign out")):
			return
		self._applyToken("")
		self.signIn.SetFocus()

	def _currentTokenBox(self):
		return self.tokenShown if self.showToken.GetValue() else self.tokenHidden

	def _tokenValue(self):
		return self._currentTokenBox().GetValue().strip()

	def _onTokenText(self, event):
		source = event.GetEventObject()
		other = self.tokenShown if source is self.tokenHidden else self.tokenHidden
		if other.GetValue() != source.GetValue():
			other.ChangeValue(source.GetValue())
		event.Skip()

	def onShowToken(self, event):
		show = self.showToken.GetValue()
		old, new = (self.tokenHidden, self.tokenShown) if show else (self.tokenShown, self.tokenHidden)
		new.ChangeValue(old.GetValue())
		self._tokenBoxes.Hide(old)
		self._tokenBoxes.Show(new)
		self._tokenBoxes.Layout()
		self.Layout()

	def onTestToken(self, event):
		token = self._tokenValue()
		if not token:
			ui.message(_("Paste your personal access token first."))
			self._currentTokenBox().SetFocus()
			return
		ui.message(_("Testing the token..."))
		self.testToken.Disable()

		def work():
			res = gh("GET", "/user", auth=False, headers={"Authorization": f"Bearer {token}"}, retries=1)
			scopes = (res.headers or {}).get("X-OAuth-Scopes")
			return Result(res.code, (res.data, scopes), res.headers)

		def done(res):
			try:
				self.testToken.Enable()
			except RuntimeError:
				return
			data, scopes = res.data if res.ok else (None, None)
			if res.ok and isinstance(data, dict):
				message = _("The token works. It belongs to {name}.").format(name=data.get("login", ""))
				missing = missing_scopes(scopes)
				if missing:
					message += "\n\n" + _("This token does not include these optional permissions, so some features may be unavailable: {list}.").format(list=", ".join(missing))
				message += "\n\n" + _("Press OK or Apply in Settings to save it.") if token != self._savedToken else ""
			elif res.code == 0:
				message = _("Could not reach GitHub. Check your internet connection.")
			elif res.code == 401:
				message = _("GitHub rejected this token. Please check it and try again.")
			else:
				message = _("The token test failed.") + " " + res.message
			wx.MessageBox(message, _("Test personal access token"), wx.OK | wx.ICON_INFORMATION, self)
			try:
				self.testToken.SetFocus()
			except RuntimeError:
				pass

		run_async(work, done)

	def onBrowse(self, event):
		dialog = wx.DirDialog(self, _("Choose the download folder"), defaultPath=self.folder.GetValue() or "")
		try:
			if dialog.ShowModal() == wx.ID_OK:
				self.folder.SetValue(dialog.GetPath())
		finally:
			dialog.Destroy()

	def _saveToken(self):
		token = self._tokenValue()
		if token == self._savedToken:
			return
		if token:
			if not save_token(token):
				ui.message(_("The token could not be saved. See the NVDA log for details."))
				return
		else:
			if not delete_token():
				ui.message(_("The token could not be deleted. See the NVDA log for details."))
				return
			monitor.stop()
			ui.message(_("Token deleted."))
		self._savedToken = token
		forget_identity()
		monitor.reset()

	def onSave(self):
		self._saveToken()
		set_pref("notificationSeconds", NOTIFICATION_INTERVALS[max(0, self.interval.GetSelection())])
		set_pref("notificationInterval", 0)
		set_pref("notificationFilter", max(0, self.notifyFilter.GetSelection()))
		set_pref("notificationDetails", self.details.GetValue())
		set_pref("notificationBeep", self.beep.GetValue())
		set_pref("notificationSound", self._soundChoice())
		set_pref("notificationSoundFile", self.soundPath)
		set_pref("markReadOnView", self.markRead.GetValue())
		set_pref("wrapFileText", self.wrap.GetValue())
		set_pref("askCommitMessage", self.askCommit.GetValue())
		set_pref("uploadProgressBeep", self.uploadBeep.GetValue())
		set_pref("downloadFolder", self.folder.GetValue().strip())
		self._saveDownloadControls()
		from .services import find_developer
		find_developer()
		monitor.start()


SEARCH_MAX_RESULTS = 1000


def sorts(kind=0):
	best = (_("Best match"), "")
	if kind == 0:
		return [best, (_("Most stars"), "stars"), (_("Most forks"), "forks"), (_("Recently updated"), "updated")]
	if kind == 1:
		return [best, (_("Most followers"), "followers"), (_("Most repositories"), "repositories"), (_("Recently joined"), "joined")]
	if kind == 2:
		return [
			(_("Recently updated"), "updated"), (_("Best match"), ""), (_("Most commented"), "comments"),
			(_("Most reactions"), "reactions"), (_("Recently created"), "created"),
		]
	return [best]


def kinds():
	return [_("Repositories"), _("Users and organizations"), _("Issues and pull requests"), _("Code")]


def remove_saved_history():
	try:
		path = os.path.join(config_dir(), "search_history.json")
		if os.path.isfile(path):
			os.remove(path)
	except OSError:
		pass


class SearchDialog(AccessibleDialog):

	def __init__(self, parent, initial_query=""):
		super().__init__(parent, _("Search Public Repositories"), (760, 620))
		self.results, self.total, self.kind = [], 0, 0
		remove_saved_history()
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("Search &for:")), 0, wx.LEFT | wx.TOP, PAD)
		self.kind_choice = wx.Choice(self, choices=kinds())
		self.kind_choice.SetSelection(0)
		self.kind_choice.Bind(wx.EVT_CHOICE, self.on_kind)
		sizer.Add(self.kind_choice, 0, wx.ALL, PAD)
		sizer.Add(wx.StaticText(self, label=_("S&ort by:")), 0, wx.LEFT, PAD)
		self.sort = wx.Choice(self, choices=[x[0] for x in sorts(0)])
		self.sort.SetSelection(0)
		self._sort_kind = 0
		sizer.Add(self.sort, 0, wx.ALL, PAD)
		sizer.Add(wx.StaticText(self, label=_("&Search (keywords, owner/repo, or a GitHub link):")), 0, wx.LEFT, PAD)
		self.query = wx.TextCtrl(self, value=initial_query, style=wx.TE_PROCESS_ENTER)
		self.query.Bind(wx.EVT_TEXT_ENTER, lambda e: self.search())
		sizer.Add(self.query, 0, wx.EXPAND | wx.ALL, PAD)
		search_row = wx.BoxSizer(wx.HORIZONTAL)
		self.add_button(search_row, _("Searc&h"), lambda e: self.search())
		sizer.Add(search_row, 0, wx.LEFT, PAD)
		sizer.Add(wx.StaticText(self, label=_("&Results:")), 0, wx.LEFT | wx.TOP, PAD)
		self.listbox = wx.ListBox(self)
		self.listbox.Bind(wx.EVT_LISTBOX_DCLICK, self.on_open)
		self.listbox.Bind(wx.EVT_KEY_DOWN, self.on_key)
		self.listbox.enter_action = lambda: self.on_open(None)
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, PAD)
		row = wx.WrapSizer(wx.HORIZONTAL)
		def button(label, action):
			return self.add_button(row, label, lambda e: action())

		self.open_button = button(_("Open Re&pository"), lambda: self.on_open(None))
		self.readme_button = button(_("&View README"), lambda: self.with_repo(lambda a: a.view_readme()))
		self.bookmark_button = button(_("Add Boo&kmark"), self.on_bookmark)
		self.star_button = button(_("S&tar"), self.on_star)
		self.fork_button = button(_("Fork Repositor&y"), lambda: self.with_repo(lambda a: a.fork()))
		self.clone_button = button(_("Copy &Clone Repository Link"), lambda: self.with_repo(lambda a: a.copy_clone_url()))
		self.link_button = button(_("Copy Repository &Link"), lambda: self.with_repo(lambda a: a.copy_link()))
		self.zip_button = button(_("Copy ZIP L&ink"), lambda: self.with_repo(lambda a: a.copy_zip_link()))
		self.download_button = button(_("&Download Repository"), lambda: self.with_repo(lambda a: a.download()))
		self.browser_button = button(_("Open in Bro&wser"), self.on_browser)
		self.copy_button = button(_("Copy Result Lin&k"), self.on_copy)
		self._details = {}
		self._stars = {}
		self._star_timer = None
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		self.listbox.Bind(wx.EVT_LISTBOX, lambda e: self.update_buttons())
		self.listbox.Bind(wx.EVT_SET_FOCUS, self._on_results_focus)
		self.listbox.Bind(wx.EVT_CONTEXT_MENU, self.on_menu)
		self.layout(sizer, focus=self.query)
		self.update_buttons()
		self._search_id = 0
		if initial_query:
			wx.CallAfter(self.search)

	def on_kind(self, event):
		kind = self.kind_choice.GetSelection()
		if kind == self._sort_kind:
			return
		self._sort_kind = kind
		self.sort.Freeze()
		try:
			self.sort.Clear()
			for label, _value in sorts(kind):
				self.sort.Append(label)
			self.sort.SetSelection(0)
		finally:
			self.sort.Thaw()

	def on_key(self, event):
		if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			self.on_open(None)
		else:
			event.Skip()

	def _label(self, item):
		from .repos import search_label
		from .repos import repo_label
		if self.kind == 0:
			return repo_label(item)
		if self.kind == 1:
			return _("{name}, {type}").format(name=item.get("login"), type=item.get("type", ""))
		if self.kind == 2:
			return search_label(item)
		repo = (item.get("repository") or {}).get("full_name", "")
		return _("{repo}: {path}").format(repo=repo, path=item.get("path", ""))

	def search(self, page=1):
		query = self.query.GetValue().strip()
		if not query:
			ui.message(_("Type something to search for."))
			self.query.SetFocus()
			return
		from .repos import open_link
		if parse_github_link(query) and open_link(self, query):
			return
		kind = self.kind_choice.GetSelection()
		if kind == 3 and not has_token():
			ui.message(_("GitHub only allows code search when you are signed in. Set your token first."))
			return
		endpoint = ["/search/repositories", "/search/users", "/search/issues", "/search/code"][kind]
		options = sorts(kind)
		sort = options[max(0, min(self.sort.GetSelection(), len(options) - 1))][1]
		params = {"q": query, "per_page": 100}
		if sort:
			params.update(sort=sort, order="desc")
		ui.message(_("Searching..."))
		self._search_id += 1
		request = self._search_id

		def done(res):
			if request != self._search_id:
				return
			if not res.ok or not isinstance(res.data, dict):
				ui.message(_("Search failed.") + " " + res.message)
				return
			items = res.data.get("items", [])
			self.kind, self.results = kind, items
			self._details.clear()
			self._stars.clear()
			self.total = res.data.get("total_count", 0)
			self.listbox.Set([self._label(r) for r in items] or [_("No search results.")])
			if not items:
				self.listbox.SetSelection(0)
			if items:
				self.listbox.SetSelection(0)
				self.listbox.SetFocus()
				self.update_buttons()
				if self.total > len(items):
					ui.message(_("{count} of {total} results").format(count=len(items), total=self.total))
				else:
					ui.message(_("{count} results").format(count=len(items)))
			else:
				self.update_buttons()
				ui.message(_("Nothing found."))

		def one(number):
			if kind == 2:
				from .repos import search_issues
				res = search_issues(query, number, 100, sort)
				if not res.ok:
					return res
				return Result(200, {"items": res.data, "total": None, "more": res.has_next}, {})
			res = gh("GET", endpoint, params=dict(params, page=number))
			if not res.ok or not isinstance(res.data, dict):
				return res
			total = res.data.get("total_count", 0)
			return Result(200, {"items": res.data.get("items", []), "total": total,
				"more": number * 100 < min(total, SEARCH_MAX_RESULTS)}, {})

		def work():
			items, total, number = [], None, 1
			while True:
				res = one(number)
				if not res.ok or not isinstance(res.data, dict):
					if items:
						break
					return res
				got = res.data["items"]
				items.extend(got)
				if res.data["total"] is not None:
					total = res.data["total"]
				if not got or not res.data["more"] or len(items) >= SEARCH_MAX_RESULTS:
					break
				number += 1
			items = items[:SEARCH_MAX_RESULTS]
			return Result(200, {"items": items, "total_count": total if total is not None else len(items)}, {})

		self.run(work, done)

	def _selected_result(self):
		i = self.listbox.GetSelection()
		return self.results[i] if 0 <= i < len(self.results) else None

	def _selected_repo(self):
		item = self._selected_result()
		if item is None or self.kind == 1:
			return None
		if self.kind == 0:
			return item.get("full_name")
		if self.kind == 2:
			url = item.get("repository_url", "")
			return url.split("/repos/", 1)[1] if "/repos/" in url else None
		return (item.get("repository") or {}).get("full_name")

	def update_buttons(self):
		from .repos import is_bookmarked
		full = self._selected_repo()
		has_result = self._selected_result() is not None
		repo_search = self.kind == 0
		key = (full or "").lower()
		self.bookmark_button.SetLabel(
			_("Remove Boo&kmark") if full and is_bookmarked(full) else _("Add Boo&kmark")
		)
		self.star_button.SetLabel(_("Uns&tar") if self._stars.get(key) else _("S&tar"))
		for control in (
			self.readme_button, self.bookmark_button, self.fork_button, self.clone_button,
			self.link_button, self.zip_button, self.download_button,
		):
			control.Show(bool(full))
		self.star_button.Show(bool(full) and has_token())
		self.open_button.SetLabel(_("Open Re&pository") if repo_search else _("Ope&n Result"))
		self.open_button.Show(has_result)
		self.browser_button.Show(has_result)
		self.copy_button.Show(has_result and not repo_search)
		self.Layout()
		if full and has_token() and key not in self._stars:
			if self._star_timer is not None:
				self._star_timer.Stop()
			self._star_timer = wx.CallLater(400, self._check_star, full)

	def _check_star(self, full):
		if not self.alive or full != self._selected_repo():
			return

		def done(res):
			if res.code in (204, 404):
				self._stars[full.lower()] = res.code == 204
				self.update_buttons()

		self.run(lambda: gh("GET", f"/user/starred/{full}"), done)

	def _on_results_focus(self, event):
		self._stars.clear()
		self.update_buttons()
		event.Skip()

	def _actions(self, full, repo):
		from .repos import RepoActions
		index = self.listbox.GetSelection()

		def changed(new):
			if self.kind == 0 and 0 <= index < len(self.results):
				self.results[index].update(new)
				self.listbox.SetString(index, self._label(self.results[index]))
			self._details.pop(full.lower(), None)
			self.update_buttons()

		def deleted():
			if self.kind == 0 and 0 <= index < len(self.results):
				del self.results[index]
				self.listbox.Delete(index)
				if self.results:
					self.listbox.SetSelection(min(index, len(self.results) - 1))
			self.update_buttons()

		actions = RepoActions(self, repo, on_changed=changed, on_deleted=deleted)
		actions.starred = self._stars.get(full.lower())
		return actions

	def with_repo(self, action):
		full = self._selected_repo()
		if not full:
			ui.message(_("Select a repository first."))
			return
		key = full.lower()
		if key in self._details:
			action(self._actions(full, self._details[key]))
			return

		def done(res):
			if not res.ok or not isinstance(res.data, dict):
				ui.message(_("That did not work.") + " " + res.message)
				return
			self._details[key] = res.data
			if full == self._selected_repo():
				action(self._actions(full, res.data))

		self.run(lambda: gh("GET", f"/repos/{full}"), done)

	def on_bookmark(self):
		from .repos import is_bookmarked, toggle_bookmark
		full = self._selected_repo()
		if not full:
			ui.message(_("Select a repository first."))
			return
		added = toggle_bookmark(full)
		if is_bookmarked(full) == added:
			ui.message(_("Bookmark added") if added else _("Bookmark removed"))
		self.update_buttons()

	def on_star(self):
		if not has_token():
			ui.message(_("Set your token first to star repositories."))
			return

		def toggle(actions):
			key = actions.full.lower()

			def after():
				self._stars[key] = actions.starred
				self.update_buttons()

			if actions.starred is not None:
				actions.toggle_star(after)
				return

			def known():
				if actions.starred is None:
					ui.message(_("Could not check whether you starred {name}.").format(name=actions.full))
				else:
					actions.toggle_star(after)

			actions.check_star(known)

		self.with_repo(toggle)

	def on_browser(self):
		from .core import open_url
		item = self._selected_result()
		if item:
			open_url(item.get("html_url"))

	def on_copy(self):
		from .core import copy_to_clipboard
		item = self._selected_result()
		if item:
			copy_to_clipboard(item.get("html_url", ""), _("Link copied."))

	def on_menu(self, event):
		if self._selected_result() is None:
			return
		position = self.menu_position(event, self.listbox)
		if not self._selected_repo():
			self.popup_menu([
				(_("&Open"), lambda: self.on_open(None)),
				(_("Open in Bro&wser"), self.on_browser),
				(_("Copy &Link"), self.on_copy),
			], position)
			return
		self.with_repo(lambda actions: self._repo_menu(actions, position))

	def _repo_menu(self, actions, position):
		from .repos import permissions

		def show():
			if permissions(actions.repo)[0]:
				entries = actions.menu_entries()
				entries = [
					(label, self.on_star if action == actions.toggle_star else
					self.on_bookmark if action == actions.toggle_bookmark else action)
					for label, action in entries
				]
			else:
				entries = [
					(_("&Open Repository"), actions.open),
					(_("Open in Bro&wser"), actions.open_in_browser),
					(_("View &README"), actions.view_readme),
					(self.bookmark_button.GetLabel(), self.on_bookmark),
				]
				if has_token():
					entries.append((self.star_button.GetLabel(), self.on_star))
				entries += [
					(_("&Fork Repository"), actions.fork),
					(_("Copy &Clone Repository Link"), actions.copy_clone_url),
					(_("Copy Repository &Link"), actions.copy_link),
					(_("Copy ZIP L&ink"), actions.copy_zip_link),
					(_("&Download Repository"), actions.download),
				]
			if self.kind != 0:
				entries += [(_("Ope&n Result"), lambda: self.on_open(None)), (_("Copy Result Link"), self.on_copy)]
			self.popup_menu(entries, position)

		def known():
			if actions.starred is not None:
				self._stars[actions.full.lower()] = actions.starred
				self.update_buttons()
			show()

		actions.check_star(known)

	def on_open(self, event):
		i = self.listbox.GetSelection()
		if i == wx.NOT_FOUND or i >= len(self.results):
			ui.message(_("Select a result first."))
			return
		item = self.results[i]
		from .repos import open_repo
		if self.kind == 0:
			open_repo(self, item["full_name"])
		elif self.kind == 1:
			pass
			show_user(self, item["login"])
		elif self.kind == 2:
			import re
			from .repos import show_conversation
			repo = re.sub(r"^.*/repos/", "", item.get("repository_url", ""))
			show_conversation(self, repo, item["number"], "pull_request" in item)
		else:
			full = (item.get("repository") or {}).get("full_name")
			path = item.get("path", "")
			if full:
				open_repo(self, full, path=path)


def show_explore(parent=None, initial_query=""):
	show_modal(SearchDialog(parent, initial_query))


def gist_label(g):
	files = list((g.get("files") or {}).keys())
	title = g.get("description") or (files[0] if files else _("Untitled"))
	count = len(files)
	return _("{title}, {count} files, {visibility}, updated {date}").format(
		title=title, count=count, visibility=_("public") if g.get("public") else _("secret"),
		date=format_date(g.get("updated_at")),
	)


def gist_text(g):
	lines = [
		g.get("description") or _("No description"),
		_("{visibility} gist. Updated {date}.").format(
			visibility=_("Public") if g.get("public") else _("Secret"), date=format_date(g.get("updated_at"))
		),
		_("Link: {url}").format(url=g.get("html_url")),
	]
	for name, f in (g.get("files") or {}).items():
		lines += ["", _("----- File: {name} -----").format(name=name), f.get("content") or _("(content not available)")]
	return "\n".join(lines)


def fetch_full_gist(gist_id):
	res = gh("GET", f"/gists/{gist_id}")
	if not res.ok or not isinstance(res.data, dict):
		return res
	for f in (res.data.get("files") or {}).values():
		if f.get("truncated") and f.get("raw_url"):
			raw = gh("GET", f["raw_url"], accept="text/plain", auth=False, binary=True, timeout=60)
			if raw.ok and isinstance(raw.data, bytes):
				f["content"] = raw.data.decode("utf-8", "replace")
				f["truncated"] = False
	return res


def show_gists(parent):
	def fetch(page, selections):
		return gh("GET", "/gists", params={"per_page": items_per_page(), "page": page})

	def view(dlg, g):
		ui.message(_("Loading gist..."))

		def done(res):
			if not res.ok:
				ui.message(_("Could not load the gist.") + " " + res.message)
				return
			full = res.data
			everything = "\n\n".join(f.get("content") or "" for f in (full.get("files") or {}).values())
			show_modal(TextViewDialog(
				dlg, _("Gist"), gist_text(full),
				buttons=[
					(_("Copy &Content"), lambda d: copy_to_clipboard(everything, _("Gist content copied."))),
					(_("Copy &Link"), lambda d: copy_to_clipboard(full.get("html_url", ""), _("Link copied."))),
					(_("Open in &Browser"), lambda d: open_url(full.get("html_url"))),
				],
				label=_("Gist &contents:"), wrap=False,
			))

		dlg.run(lambda: fetch_full_gist(g["id"]), done)

	def new_gist(dlg, _item):
		values = ask_form(
			dlg, _("New Gist"),
			[
				(_("&Description (optional):"), "desc", False, ""),
				(_("File &name:"), "name", False, "snippet.txt", True),
				(_("&Content (filled from the clipboard):"), "content", True, get_clipboard_text(), True),
			],
			checks=[(_("Make this gist &public (otherwise it is secret)"), "public", False)],
			ok_label=_("&Create Gist"),
		)
		if not values:
			return
		body = {
			"description": values["desc"].strip(), "public": values["public"],
			"files": {values["name"].strip(): {"content": values["content"]}},
		}
		ui.message(_("Creating gist..."))

		def done(res):
			if res.ok:
				copy_to_clipboard(res.data.get("html_url", "") if isinstance(res.data, dict) else "", _("Gist created. Link copied to the clipboard."))
				dlg.load(1)
			else:
				ui.message(_("Could not create the gist.") + " " + res.message)

		dlg.run(lambda: gh("POST", "/gists", body=body), done)

	def edit(dlg, g):
		ui.message(_("Loading gist..."))

		def loaded(res):
			if not res.ok or not isinstance(res.data, dict):
				ui.message(_("Could not load the gist.") + " " + res.message)
				return
			files = res.data.get("files") or {}
			if len(files) != 1:
				ui.message(_("This gist has several files. Edit it in the browser."))
				open_url(res.data.get("html_url"))
				return
			name, f = next(iter(files.items()))
			if f.get("truncated"):
				ui.message(_("This file is too large to edit here. Edit it in the browser."))
				open_url(res.data.get("html_url"))
				return
			values = ask_form(
				dlg, _("Edit Gist"),
				[
					(_("&Description:"), "desc", False, res.data.get("description") or ""),
					(_("&Content of {name}:").format(name=escape_label(name)), "content", True, f.get("content") or "", True),
				],
				ok_label=_("&Save"),
			)
			if not values:
				return

			def saved(result):
				if result.ok:
					ui.message(_("Gist saved."))
					dlg.reload()
				else:
					ui.message(_("Could not save the gist.") + " " + result.message)

			body = {"description": values["desc"].strip(), "files": {name: {"content": values["content"]}}}
			dlg.run(lambda: gh("PATCH", f"/gists/{g['id']}", body=body), saved)

		dlg.run(lambda: fetch_full_gist(g["id"]), loaded)

	def delete(dlg, g):
		if not confirm_typed(dlg, _("Delete Gist"), _("This permanently deletes the gist."), "DELETE"):
			ui.message(_("Deletion cancelled."))
			return

		def done(res):
			if res.ok:
				ui.message(_("Gist deleted."))
				dlg.forget(g)
				dlg.reload()
			else:
				ui.message(_("Could not delete the gist.") + " " + res.message)

		dlg.run(lambda: gh("DELETE", f"/gists/{g['id']}"), done)

	actions = [
		(_("&View Gist"), view),
		(_("&New Gist"), new_gist, False),
		(_("&Edit Gist"), edit),
		(_("&Delete Gist"), delete),
		(_("Open in &Browser"), lambda d, g: open_url(g.get("html_url"))),
	]
	show_modal(PagedListDialog(
		parent, _("My Gists"), fetch, gist_label, actions,
		empty=_("You have no gists. Choose New Gist to create one."),
	))


def describe(resources):
	names = {
		"core": _("General requests"), "search": _("Searches"), "code_search": _("Code searches"),
		"graphql": _("GraphQL"), "actions_runner_registration": _("Actions"),
	}
	lines = []
	now = time.time()
	for key, label in names.items():
		item = resources.get(key)
		if not item:
			continue
		minutes = max(0, int((item.get("reset", now) - now) // 60))
		lines.append(_("{label}: {remaining} of {limit} left. Resets in {minutes} minutes.").format(
			label=label, remaining=item.get("remaining", 0), limit=item.get("limit", 0), minutes=minutes
		))
	return lines


def show_status(parent):
	def work():
		res = gh("GET", "/rate_limit")
		if not res.ok:
			return res
		user = gh("GET", "/user")
		return Result(200, (res.data, user.data if user.ok else None), {})

	def done(res):
		from .core import say
		if not res.ok:
			say(_("Could not check GitHub.") + " " + res.message)
			return
		data, user = res.data
		lines = [_("Signed in as {name}.").format(name=user.get("login")) if user else _("Not signed in. Requests are limited.")]
		lines += describe((data or {}).get("resources", {}))
		show_modal(TextViewDialog(parent, _("GitHub Status"), "\n".join(lines), label=_("&Status:")))

	run_async(work, done)


def user_guide_path():
	path = addonHandler.getCodeAddon().path
	for language in ("en",):
		candidate = os.path.join(path, "doc", language, "readme.html")
		if os.path.isfile(candidate):
			return candidate
	return ""


def needs_token(parent, action):
	def run():
		if require_token(parent):
			action()
	return run


class MainMenuDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("GitHub for NVDA"), (440, 520), resizable=False)
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("&Menu:")), 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
		entries = [
			(_("My Profile"), needs_token(self, lambda: show_profile(self))),
			(_("My Work"), needs_token(self, lambda: show_my_work(self))),
			(_("My Repositories"), needs_token(self, lambda: show_my_repos(self))),
			(_("Bookmarked Repositories"), lambda: show_bookmarks(self)),
			(_("GitHub Settings"), needs_token(self, lambda: show_settings_menu(self))),
			(_("Search Public Repositories"), lambda: show_explore(self)),
			(_("Open Link or Repository"), self.open_by_name),
			(_("Notifications"), needs_token(self, lambda: show_notifications(self))),
			(_("Gists"), needs_token(self, lambda: show_gists(self))),
			(_("GitHub Status"), lambda: show_status(self)),
		]
		from .services import show_downloads
		entries.append((_("Repository Monitor"), lambda: show_downloads(self)))
		from . import services as announce
		if announce.is_developer:
			entries.append((_("Send Notification to Users"), lambda: announce.send_notification(self)))
		wx.CallLater(500, announce.check, self)
		from . import services as feedback
		entries.append((_("Send Feedback to Developer"), lambda: feedback.send_feedback(self)))
		if announce.is_developer:
			entries.append((_("Users Feedback"), lambda: feedback.open_inbox(self)))
		wx.CallLater(900, feedback.check_replies, self)
		docs = user_guide_path()
		if docs:
			entries.append((_("User Guide in Browser"), lambda: os.startfile(docs) if hasattr(os, "startfile") else None))
		self.entries = entries
		self.listbox = wx.ListBox(self, choices=[label for label, _action in entries], size=(400, 300))
		self.listbox.SetSelection(0)
		self.listbox.enter_action = self.choose
		self.listbox.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.choose())
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, 8)
		sizer.Add(self.close_button(_("&Exit")), 0, wx.ALIGN_RIGHT | wx.ALL, 8)
		self.layout(sizer, fit=True, focus=self.listbox)

	def choose(self):
		index = self.listbox.GetSelection()
		if index != wx.NOT_FOUND:
			self.entries[index][1]()

	def open_by_name(self):
		clip = get_clipboard_text().strip()
		start = clip if clip and len(clip) < 300 and parse_github_link(clip) else ""
		text = prompt_text(self, _("Open Link or Repository"), _("Repository &name (owner/repo), user name, or GitHub link:"), start)
		if not text:
			return
		if not open_link(self, text.strip()):
			if text.strip() and "/" not in text and " " not in text.strip():
				pass
				show_user(self, text.strip().lstrip("@"))
			else:
				ui.message(_("Enter a repository as owner/repo, for example nvaccess/nvda, or paste a GitHub link."))


def open_main_dialog():
	if not has_token():
		dialog = LoginDialog(gui.mainFrame)
		show_modal(dialog)
		if not dialog.signed_in:
			return
	show_modal(MainMenuDialog(gui.mainFrame))


MAX_SECONDS = 30

_FIRST_AUDIO_STREAM = 0xFFFFFFFD
_END_OF_STREAM = 2


class _GUID(ctypes.Structure):
	_fields_ = [("data", c_ubyte * 16)]

	def __init__(self, text):
		super().__init__()
		self.data[:] = uuid.UUID(text).bytes_le


_MAJOR_TYPE = "48eba18e-f8c9-4687-bf11-0a74c9f96a8f"
_SUBTYPE = "f7e34c9a-42e8-4714-b74b-cb29d72c35e5"
_AUDIO = "73647561-0000-0010-8000-00aa00389b71"
_PCM = "00000001-0000-0010-8000-00aa00389b71"
_CHANNELS = "37e48bf5-645e-4c5b-89de-ada9e29b696a"
_RATE = "5faeeae7-0290-4c31-9e8a-c534f68d9dba"
_BITS = "f2deb57f-40fa-4764-aa33-ed4f2d1ff669"


def _call(obj, index, argtypes, *args):
	table = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
	method = ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p, *argtypes)(table[index])
	return method(obj, *args)


def _release(obj):
	if obj:
		table = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
		ctypes.WINFUNCTYPE(c_uint32, c_void_p)(table[2])(obj)


def to_wav(source, target):
	ole32, mfplat, mfreadwrite = ctypes.oledll.ole32, ctypes.oledll.mfplat, ctypes.oledll.mfreadwrite
	ole32.CoInitializeEx(None, 0)
	try:
		mfplat.MFStartup(0x00020070, 1)
		try:
			_convert(source, target, mfplat, mfreadwrite)
		finally:
			mfplat.MFShutdown()
	finally:
		ole32.CoUninitialize()


def _convert(source, target, mfplat, mfreadwrite):
	reader, wanted, actual = c_void_p(), c_void_p(), c_void_p()
	try:
		mfreadwrite.MFCreateSourceReaderFromURL(c_wchar_p(source), None, byref(reader))
		mfplat.MFCreateMediaType(byref(wanted))
		guid = POINTER(_GUID)
		_call(wanted, 24, (guid, guid), byref(_GUID(_MAJOR_TYPE)), byref(_GUID(_AUDIO)))
		_call(wanted, 24, (guid, guid), byref(_GUID(_SUBTYPE)), byref(_GUID(_PCM)))
		_call(wanted, 21, (guid, c_uint32), byref(_GUID(_BITS)), 16)
		_call(reader, 7, (c_uint32, c_void_p, c_void_p), _FIRST_AUDIO_STREAM, None, wanted)
		_call(reader, 6, (c_uint32, POINTER(c_void_p)), _FIRST_AUDIO_STREAM, byref(actual))

		def number(key):
			value = c_uint32()
			_call(actual, 7, (guid, POINTER(c_uint32)), byref(_GUID(key)), byref(value))
			return value.value

		channels, rate, bits = number(_CHANNELS), number(_RATE), number(_BITS)
		limit = MAX_SECONDS * rate * channels * bits // 8
		sound = bytearray()
		while len(sound) < limit:
			stream, flags, stamp, sample = c_uint32(), c_uint32(), c_longlong(), c_void_p()
			_call(
				reader, 9, (c_uint32, c_uint32, POINTER(c_uint32), POINTER(c_uint32), POINTER(c_longlong), POINTER(c_void_p)),
				_FIRST_AUDIO_STREAM, 0, byref(stream), byref(flags), byref(stamp), byref(sample),
			)
			if sample:
				buffer = c_void_p()
				try:
					_call(sample, 41, (POINTER(c_void_p),), byref(buffer))
					data, length = c_void_p(), c_uint32()
					_call(buffer, 3, (POINTER(c_void_p), c_void_p, POINTER(c_uint32)), byref(data), None, byref(length))
					sound += ctypes.string_at(data, length.value)
					_call(buffer, 4, ())
				finally:
					_release(buffer)
					_release(sample)
			if flags.value & _END_OF_STREAM:
				break
		if not sound:
			raise ValueError("The file has no sound")
		with wave.open(target, "wb") as out:
			out.setnchannels(channels)
			out.setsampwidth(bits // 8)
			out.setframerate(rate)
			out.writeframes(bytes(sound[:limit]))
	finally:
		_release(actual)
		_release(wanted)
		_release(reader)


_WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


def graphql(query, variables=None):
	res = gh("POST", "/graphql", body={"query": query, "variables": variables or {}})
	if not res.ok:
		return res
	payload = res.data if isinstance(res.data, dict) else {}
	data = payload.get("data")
	errors = payload.get("errors")
	if errors and not data:
		return Result(422, {"errors": errors}, res.headers)
	return Result(200, data or {}, res.headers)


_SUMMARY_FIELDS = """
  status { emoji message expiresAt indicatesLimitedAvailability }
  pinnedItems(first: 6, types: [REPOSITORY]) { totalCount }
"""

_PINNED_FIELDS = """
  pinnedItems(first: 6, types: [REPOSITORY]) {
    nodes {
      ... on Repository {
        nameWithOwner name description url isPrivate isFork isArchived
        stargazerCount forkCount
        primaryLanguage { name }
      }
    }
  }
"""

_CONTRIBUTIONS_FIELDS = """
  contributionsCollection {
    contributionCalendar {
      totalContributions
      weeks { contributionDays { date contributionCount weekday } }
    }
  }
"""


def profile_query(fields, login="", own=True):
	if own:
		res = graphql("query { viewer { " + fields + " } }")
		key = "viewer"
	else:
		res = graphql("query($login: String!) { user(login: $login) { " + fields + " } }", {"login": login})
		key = "user"
	if not res.ok or not isinstance(res.data, dict):
		return res
	return Result(200, res.data.get(key) or {}, res.headers)


_STATUS_MUTATION = """
mutation($emoji: String, $message: String, $expires: DateTime, $busy: Boolean) {
  changeUserStatus(input: {emoji: $emoji, message: $message, expiresAt: $expires, limitedAvailability: $busy}) {
    status { message emoji }
  }
}
"""


def load_extras(login, plan_name="", own=True):

	def summary():
		res = profile_query(_SUMMARY_FIELDS, login, own)
		return res.data if res.ok else None

	def orgs():
		res = gh_paged("/user/orgs", max_items=500) if own else Result(0, None, {})
		if not res.ok and login:
			res = gh_paged(f"/users/{q(login)}/orgs", max_items=500)
		return res.data if res.ok and isinstance(res.data, list) else None

	def social():
		res = gh_paged("/user/social_accounts", max_items=200) if own else Result(0, None, {})
		if not res.ok and login:
			res = gh_paged(f"/users/{q(login)}/social_accounts", max_items=200)
		return res.data if res.ok and isinstance(res.data, list) else None

	def achievements():
		return fetch_achievements(login, plan_name)

	extras = {}
	jobs = {"summary": summary, "orgs": orgs, "social": social, "achievements": achievements}
	with ThreadPoolExecutor(max_workers=4) as pool:
		futures = {name: pool.submit(job) for name, job in jobs.items()}
		for name, future in futures.items():
			try:
				extras[name] = future.result()
			except Exception:
				extras[name] = None
	return extras


def count_text(value):
	return str(value) if value is not None else _("unavailable")


def status_text(summary):
	if summary is None:
		return None
	status = summary.get("status")
	if not status or not (status.get("message") or status.get("emoji")):
		return _("not set")
	parts = [p for p in (status.get("emoji"), status.get("message")) if p]
	text = " ".join(parts)
	notes = []
	if status.get("indicatesLimitedAvailability"):
		notes.append(_("busy"))
	if status.get("expiresAt"):
		notes.append(_("clears {when}").format(when=format_datetime(status["expiresAt"])))
	return text + (" (" + ", ".join(notes) + ")" if notes else "")


def extra_rows(extras):
	extras = extras or {}
	summary = extras.get("summary")
	pinned = ((summary or {}).get("pinnedItems") or {}).get("totalCount") if summary else None
	orgs = extras.get("orgs")
	badges = extras.get("achievements")
	social = extras.get("social")
	return [
		(_("Pinned Repositories"), count_text(pinned)),
		(_("Organizations"), count_text(len(orgs) if orgs is not None else None)),
		(_("Achievements and Badges"), count_text(len(badges) if badges is not None else None)),
		(_("Status"), status_text(summary) or _("unavailable")),
		(_("Social Media Links"), count_text(len(social) if social is not None else None)),
	]


def _pinned_as_rest(node):
	return {
		"full_name": node.get("nameWithOwner"), "name": node.get("name"), "html_url": node.get("url"),
		"description": node.get("description"), "private": node.get("isPrivate"),
		"fork": node.get("isFork"), "archived": node.get("isArchived"),
		"stargazers_count": node.get("stargazerCount", 0), "forks_count": node.get("forkCount", 0),
		"language": (node.get("primaryLanguage") or {}).get("name"),
	}


def show_pinned(parent, login="", own=True):
	from .repos import open_repo
	from .repos import repo_label
	from .core import current_login

	def fetch(page, selections):
		res = profile_query(_PINNED_FIELDS, login, own)
		if not res.ok:
			return res
		nodes = ((res.data.get("pinnedItems") or {}).get("nodes")) or []
		return Result(200, [_pinned_as_rest(n) for n in nodes if n and n.get("nameWithOwner")], {})

	def bookmark(dlg, repo):
		ui.message(_("Bookmark added") if toggle_bookmark(repo["full_name"]) else _("Bookmark removed"))

	actions = [
		(_("&Open"), lambda d, r: open_repo(d, r["full_name"])),
		(_("Open in &Browser"), lambda d, r: open_url(r.get("html_url"))),
		(_("Add or Remove &Bookmark"), bookmark),
		(_("Copy &Link"), lambda d, r: copy_to_clipboard(r.get("html_url", ""), _("Link copied."))),
	]
	if own:
		actions.append((_("Customize Pi&ns on GitHub"), lambda d, r: customize_pins(), False))

	def customize_pins():
		def done(login):
			open_url("https://github.com/" + (login if isinstance(login, str) else ""))
			ui.message(_("On your profile page, choose Customize your pins. Then press F5 here to refresh."))

		run_async(current_login, done)

	show_modal(PagedListDialog(
		parent, _("Pinned Repositories") if own else _("Pinned Repositories of {name}").format(name=login), fetch, repo_label, actions,
		empty=_("No pinned repositories. Choose Customize Pins on GitHub to add some.") if own else _("This user has no pinned repositories."),
	))


def _plural(count, one, many):
	return one if count == 1 else many


def contribution_text(calendar):
	weeks = [w.get("contributionDays") or [] for w in calendar.get("weeks") or []]
	days = [d for week in weeks for d in week]
	total = calendar.get("totalContributions", 0)
	lines = [_("Contributions in the last year: {count}").format(count=total), ""]
	if not days:
		return "\n".join(lines)

	active = sum(1 for d in days if d["contributionCount"] > 0)
	lines.append(_("Days with contributions: {active} of {total}").format(active=active, total=len(days)))
	best = max(days, key=lambda d: d["contributionCount"])
	if best["contributionCount"] > 0:
		lines.append(_("Busiest day: {date}, {count} contributions").format(date=best["date"], count=best["contributionCount"]))

	longest = run = 0
	for d in days:
		run = run + 1 if d["contributionCount"] > 0 else 0
		longest = max(longest, run)
	current = 0
	for index, d in enumerate(reversed(days)):
		if d["contributionCount"] > 0:
			current += 1
		elif index == 0:
			continue
		else:
			break
	lines.append(_("Longest streak: {count} days").format(count=longest))
	lines.append(_("Current streak: {count} days").format(count=current))

	lines += ["", _("Contributions by month:")]
	months = {}
	for d in days:
		months[d["date"][:7]] = months.get(d["date"][:7], 0) + d["contributionCount"]
	for key, count in months.items():
		try:
			name = datetime.strptime(key, "%Y-%m").strftime("%B %Y")
		except ValueError:
			name = key
		lines.append(f"{name}: {count}")

	lines += ["", _("Contributions by week:")]
	for week in weeks:
		if not week:
			continue
		count = sum(d["contributionCount"] for d in week)
		detail = ", ".join(
			f"{_WEEKDAYS[d.get('weekday', 0) % 7]} {d['contributionCount']}" for d in week
		)
		lines.append(_("Week of {date}: {count} contributions. {detail}").format(date=week[0]["date"], count=count, detail=detail))
	return "\n".join(lines)


def show_contributions(parent, login, own=True):
	def work():
		return profile_query(_CONTRIBUTIONS_FIELDS, login, own)

	def done(res):
		if not res.ok:
			ui.message(_("Could not load the contribution graph.") + " " + res.message)
			return
		calendar = (res.data.get("contributionsCollection") or {}).get("contributionCalendar")
		if not calendar:
			ui.message(_("GitHub returned no contribution data."))
			return
		show_modal(TextViewDialog(
			parent, _("Contribution Graph"), contribution_text(calendar),
			buttons=[
				(_("Copy &Text"), lambda d: copy_to_clipboard(d.text.GetValue(), _("Contribution graph copied."))),
				(_("Open in &Browser"), lambda d: open_url(f"https://github.com/{login}")),
			],
			label=_("Contribution &graph:"), wrap=False,
		))

	ui.message(_("Loading the contribution graph..."))
	parent.run(work, done)


def show_organizations(parent, login, own=True):
	from .repos import show_repo_list

	def fetch(page, selections):
		params = {"per_page": items_per_page(), "page": page}
		res = gh("GET", "/user/orgs", params=params) if own else Result(0, None, {})
		if not res.ok and login:
			res = gh("GET", f"/users/{q(login)}/orgs", params=params)
		return res

	def label(org):
		description = org.get("description")
		return org.get("login", "") + (", " + description if description else "")

	def repos(dlg, org):
		show_repo_list(dlg, _("{name}'s repositories").format(name=org["login"]), f"/orgs/{q(org['login'])}/repos", {"sort": "updated"})

	actions = [
		(_("View &Profile"), lambda d, o: show_user(d, o["login"])),
		(_("&View Repositories"), repos),
		(_("Open in &Browser"), lambda d, o: open_url(f"https://github.com/{o['login']}")),
	]
	show_modal(PagedListDialog(
		parent, _("My Organizations") if own else _("Organizations of {name}").format(name=login), fetch, label, actions,
		empty=_("You are not a member of any organizations that are visible to this token.") if own else _("This user has no public organization memberships."),
	))


_ACHIEVEMENT_LINK = re.compile(r"[?&;]achievement=([a-z0-9-]+)", re.I)
_ACHIEVEMENT_ALT = re.compile(r"""<img\b[^>]*?\balt\s*=\s*["']\s*Achievement:\s*([^"']+?)\s*["']""", re.I)
_ACHIEVEMENT_ANCHOR = re.compile(r"<a\b[^>]*?[?&;]achievement=([a-z0-9-]+)[^>]*>(.*?)</a>", re.I | re.S)
_TIER_LABEL = re.compile(r"""achievement-tier-label[^>]*>\s*x\s*(\d+)""", re.I)
_PRO_LABEL = re.compile(r"""class\s*=\s*["'][^"']*\bLabel\b[^"']*["'][^>]*>\s*Pro\s*<""", re.I)
_STAFF_LABEL = re.compile(r"""class\s*=\s*["'][^"']*\bLabel\b[^"']*["'][^>]*>\s*Staff\s*<""", re.I)
_ACHIEVEMENT_TITLE = re.compile(r"""\btitle\s*=\s*["']\s*Achievement:\s*([^"']+?)\s*["']""", re.I)
_ACHIEVEMENT_ASSET = re.compile(r"""githubassets\.com/assets/([a-z0-9-]+?)-default-[0-9a-f]{6,}\.(?:png|webp|svg)""", re.I)
_KNOWN_ACHIEVEMENTS = (
	"arctic-code-vault-contributor", "pull-shark", "starstruck", "quickdraw", "yolo", "galaxy-brain",
	"pair-extraordinaire", "public-sponsor", "open-sourcerer", "heart-on-your-sleeve", "highlight",
	"mars-2020-contributor", "security-bug-bounty-hunter",
)
_PROFILE_MARKERS = re.compile(r"""p-nickname|vcard-names|user-profile|og:type["']\s+content=["']profile""", re.I)
_ACHIEVEMENT_NAMES = {"yolo": "YOLO", "github-pro": "GitHub Pro"}

_PAGE_HEADERS = {
	"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 GitHubForNVDA",
	"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
	"Accept-Language": "en-US,en;q=0.9",
	"X-GitHub-Api-Version": None,
}


def achievement_title(slug):
	return _ACHIEVEMENT_NAMES.get(slug) or " ".join(word.capitalize() for word in slug.split("-"))


def _key(text):
	return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def parse_achievements(html):
	import html as htmllib

	html = html or ""
	found, order = {}, []

	def add(name, tier=None):
		name = " ".join(htmllib.unescape(name or "").split())
		key = _key(name)
		if not key:
			return
		if key not in found:
			found[key] = {"name": name, "tier": tier}
			order.append(key)
		elif tier and not found[key]["tier"]:
			found[key]["tier"] = tier

	events = []
	for m in _ACHIEVEMENT_ANCHOR.finditer(html):
		inner = m.group(2)
		alt = _ACHIEVEMENT_ALT.search(inner)
		tier = _TIER_LABEL.search(inner)
		events.append((m.start(), alt.group(1) if alt else achievement_title(m.group(1)), tier.group(1) if tier else None))
	for m in _ACHIEVEMENT_ALT.finditer(html):
		events.append((m.start(), m.group(1), None))
	for m in _ACHIEVEMENT_TITLE.finditer(html):
		events.append((m.start(), m.group(1), None))
	for m in _ACHIEVEMENT_LINK.finditer(html):
		events.append((m.start(), achievement_title(m.group(1)), None))
	if not events:
		for m in _ACHIEVEMENT_ASSET.finditer(html):
			if m.group(1).lower() in _KNOWN_ACHIEVEMENTS:
				events.append((m.start(), achievement_title(m.group(1).lower()), None))
	for _pos, name, tier in sorted(events, key=lambda e: e[0]):
		add(name, tier)
	return [found[k] for k in order]


def _looks_like_profile(html, login):
	return bool(_PROFILE_MARKERS.search(html)) or (login.lower() in html[:20000].lower() and "<html" in html[:2000].lower())


def _page_flags(html):
	lower = html.lower()
	return {
		"pro": bool(_PRO_LABEL.search(html)),
		"developer": "developer program member" in lower or "github developer program" in lower,
		"staff": bool(_STAFF_LABEL.search(html)),
	}


def _read_page(login, params):
	res = None
	for attempt in range(2):
		res = gh(
			"GET", f"https://github.com/{q(login)}", params=params, accept=_PAGE_HEADERS["Accept"],
			auth=False, headers=_PAGE_HEADERS, retries=2,
		)
		if res.code in (403, 429) and attempt == 0:
			time.sleep(2.0)
			continue
		break
	log.debug("GitHub for NVDA: profile page %s %s answered %s", login, params or "", res.code)
	if res.code in (403, 429):
		return None, _("GitHub is limiting requests to its website right now. Try again in a minute."), False
	if res.code == 404:
		return None, _("GitHub does not have a profile page for {name}.").format(name=login), True
	if not res.ok or not isinstance(res.data, str):
		return None, (res.message if res.code else _("GitHub could not be reached.")), False
	if not _looks_like_profile(res.data, login):
		return None, _("GitHub returned a page that is not a profile."), False
	return res.data, "", False


def load_achievements(login, plan_name=""):
	if not login:
		return None, _("No user name is known for this profile.")
	parsed, flags, loaded, problem = [], {}, False, ""
	for params in (None, {"tab": "achievements"}):
		html, why, stop = _read_page(login, params)
		if html is None:
			problem = why or problem
			if stop:
				return None, why
			continue
		loaded = True
		flags = {k: flags.get(k, False) or v for k, v in _page_flags(html).items()}
		parsed = parse_achievements(html)
		if parsed:
			break
	if not loaded:
		return None, problem or _("GitHub's achievements page could not be read.")
	items = [{"name": a["name"], "kind": _("achievement"), "tier": a["tier"]} for a in parsed]
	if flags.get("pro") or (plan_name or "").lower() == "pro":
		items.append({"name": _("GitHub Pro"), "kind": _("badge"), "tier": None})
	if flags.get("developer"):
		items.append({"name": _("Developer Program Member"), "kind": _("badge"), "tier": None})
	if flags.get("staff"):
		items.append({"name": _("GitHub Staff"), "kind": _("badge"), "tier": None})
	return items, ""


def fetch_achievements(login, plan_name=""):
	return load_achievements(login, plan_name)[0]


def achievement_label(item):
	parts = [item["name"], item["kind"]]
	if item.get("tier"):
		parts.append(_("level {tier}").format(tier=item["tier"]))
	return ", ".join(parts)


class _Problem(Result):

	__slots__ = ()

	@property
	def message(self):
		return self.data


def show_achievements(parent, login, plan_name=""):
	def fetch(page, selections):
		items, problem = load_achievements(login, plan_name)
		if items is None:
			return _Problem(0, problem, {})
		return local_fetch(items)(page, selections)

	actions = [
		(_("Open in &Browser"), lambda d, a: open_url(f"https://github.com/{login}?tab=achievements")),
		(_("Copy &Name"), lambda d, a: copy_to_clipboard(a["name"], _("Name copied."))),
	]
	show_modal(PagedListDialog(
		parent, _("Achievements and Badges"), fetch, achievement_label, actions,
		empty=_("No achievements or badges were found. Earn them on GitHub by contributing."),
		info=_("GitHub has no API for achievements, so this list is read from the public profile page. Use Open in Browser if it looks incomplete."),
	))


def clear_after_options():
	return [
		(_("Never"), None),
		(_("30 minutes"), timedelta(minutes=30)),
		(_("1 hour"), timedelta(hours=1)),
		(_("4 hours"), timedelta(hours=4)),
		(_("Today"), "today"),
		(_("This week"), "week"),
	]


def expiry_time(choice, now=None):
	options = clear_after_options()
	rule = options[choice][1] if 0 <= choice < len(options) else None
	if rule is None:
		return None
	now = now or datetime.now().astimezone()
	if rule == "today":
		moment = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
	elif rule == "week":
		moment = (now + timedelta(days=7 - ((now.weekday() + 1) % 7))).replace(hour=0, minute=0, second=0, microsecond=0)
	else:
		moment = now + rule
	return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def edit_status(parent, summary, done_callback):
	current = (summary or {}).get("status") or {}
	dlg = FormDialog(
		parent, _("Edit Status"),
		[
			(_("Status &message (leave this and the emoji empty to clear your status):"), "message", False, current.get("message") or ""),
			(_("&Emoji (a short code such as :palm_tree: or an emoji character):"), "emoji", False, current.get("emoji") or ""),
		],
		checks=[(_("I am &busy (shows limited availability)"), "busy", bool(current.get("indicatesLimitedAvailability")))],
		choices=[(_("Clear status &after:"), "expires", [c[0] for c in clear_after_options()], 0)],
		ok_label=_("&Save Status"),
	)
	values = None
	try:
		if dlg.ShowModal() == wx.ID_OK:
			values = dlg.values
	finally:
		dlg.Destroy()
	if values is None:
		return
	message = (values.get("message") or "").strip()
	emoji = (values.get("emoji") or "").strip()
	clearing = not message and not emoji
	variables = {
		"message": message or None, "emoji": emoji or None,
		"expires": None if clearing else expiry_time(values.get("expires", 0)),
		"busy": False if clearing else bool(values.get("busy")),
	}

	def work():
		return graphql(_STATUS_MUTATION, variables)

	def done(res):
		if res.ok:
			ui.message(_("Status cleared.") if clearing else _("Status updated."))
			done_callback()
		else:
			ui.message(_("Could not update your status.") + " " + res.message + " " + _("This needs a token with the user permission."))

	ui.message(_("Saving your status..."))
	parent.run(work, done)


def social_label(account):
	provider = account.get("provider") or "generic"
	name = _("Link") if provider == "generic" else provider.capitalize()
	return f"{name}: {account.get('url', '')}"


def show_social_links(parent, login, own=True):
	def fetch(page, selections):
		params = {"per_page": items_per_page(), "page": page}
		res = gh("GET", "/user/social_accounts", params=params) if own else Result(0, None, {})
		if not res.ok and login:
			res = gh("GET", f"/users/{q(login)}/social_accounts", params=params)
		return res

	actions = [
		(_("Open in &Browser"), lambda d, a: open_url(a.get("url"))),
		(_("Copy &Link"), lambda d, a: copy_to_clipboard(a.get("url", ""), _("Link copied."))),
	]
	show_modal(PagedListDialog(
		parent, _("Social Media Links") if own else _("Social Media Links of {name}").format(name=login), fetch, social_label, actions,
		empty=_("You have no social media links. Use Edit Social Media Links in your profile to add some.") if own else _("This user has no social media links."),
	))


def edit_social_links(parent, accounts, done_callback):
	if accounts is None:
		ui.message(_("Your social media links could not be loaded, so they cannot be edited now. Reload your profile and try again."))
		return
	old_urls = [a.get("url", "") for a in accounts if a.get("url")]
	dlg = FormDialog(
		parent, _("Edit Social Media Links"),
		[(_("Social media &links, one web address per line (GitHub allows up to four). Remove a line to delete that link:"), "links", True, "\n".join(old_urls))],
		ok_label=_("&Save Links"),
	)
	values = None
	try:
		if dlg.ShowModal() == wx.ID_OK:
			values = dlg.values
	finally:
		dlg.Destroy()
	if values is None:
		return
	new_urls = []
	for line in (values.get("links") or "").splitlines():
		line = line.strip()
		if not line:
			continue
		if not re.match(r"^https?://", line, re.IGNORECASE):
			line = "https://" + line
		if line not in new_urls:
			new_urls.append(line)
	to_delete = [u for u in old_urls if u not in new_urls]
	to_add = [u for u in new_urls if u not in old_urls]
	if not to_delete and not to_add:
		ui.message(_("No changes to save."))
		return

	def work():
		if to_delete:
			res = gh("DELETE", "/user/social_accounts", body={"account_urls": to_delete})
			if not res.ok:
				return res
		if to_add:
			res = gh("POST", "/user/social_accounts", body={"account_urls": to_add})
			if not res.ok:
				return res
		return Result(200, None, {})

	def done(res):
		if res.ok:
			ui.message(_("Social media links updated."))
		else:
			ui.message(_("Could not update your social media links.") + " " + res.message + " " + _("This needs a token with the user permission."))
		done_callback()

	ui.message(_("Saving your social media links..."))
	parent.run(work, done)


_USERNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")


def valid_username(name):
	return bool(_USERNAME.fullmatch(name or ""))


def public_email(p, emails=None):
	if p.get("email"):
		return p["email"]
	for entry in emails or []:
		if entry.get("visibility") == "public" and entry.get("email"):
			return entry["email"]
	return ""


def profile_text(p, starred, emails=None, extras=None):
	plan = ((p.get("plan") or {}).get("name") or _("free")).capitalize()
	rows = [
		(_("Username"), p.get("login")), (_("Account type"), p.get("type", "User")),
		(_("Name"), p.get("name") or _("not set")),
		(_("Email"), public_email(p, emails) or _("not public (use Edit Email to make it public)")),
		(_("Bio"), p.get("bio") or _("not set")),
		(_("Company"), p.get("company") or _("not set")),
		(_("Location"), p.get("location") or _("not set")),
		(_("Website"), p.get("blog") or _("not set")),
		(_("Public repositories"), p.get("public_repos", 0)),
		(_("Private repositories"), p.get("total_private_repos", p.get("owned_private_repos", 0))),
		(_("Starred repositories"), starred),
		(_("Public gists"), p.get("public_gists", 0)), (_("Private gists"), p.get("private_gists", 0)),
		(_("Followers"), p.get("followers", 0)), (_("Following"), p.get("following", 0)),
	] + extra_rows(extras) + [
		(_("GitHub plan"), plan), (_("Account created"), format_datetime(p.get("created_at"))),
	]
	return "\n".join(f"{k}: {v}" for k, v in rows)


class EmailVisibilityDialog(AccessibleDialog):

	def __init__(self, parent, message, action_label):
		super().__init__(parent, _("Edit Email"), (460, -1), resizable=False)
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(make_label(self, message, wrap=420), 0, wx.ALL, PAD)
		row = wx.BoxSizer(wx.HORIZONTAL)
		cancel = wx.Button(self, wx.ID_CANCEL, _("&Cancel"))
		action = wx.Button(self, wx.ID_OK, action_label)
		action.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.ID_OK))
		row.Add(cancel, 0, wx.ALL, PAD)
		row.Add(action, 0, wx.ALL, PAD)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		cancel.SetDefault()
		self.layout(sizer, fit=True, focus=cancel)


class ProfileDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("My GitHub Profile"), (600, 580))
		self.profile, self.extras = {}, {}
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("Profile &details:")), 0, wx.ALL, PAD)
		self.text = wx.TextCtrl(self, value=_("Loading..."), style=wx.TE_MULTILINE | wx.TE_READONLY)
		sizer.Add(self.text, 1, wx.EXPAND | wx.ALL, PAD)
		row = wx.WrapSizer(wx.HORIZONTAL)
		self.add_button(row, _("View &Pinned Repositories"), lambda e: show_pinned(self))
		self.add_button(row, _("View Contribution &Graph"), lambda e: show_contributions(self, self.profile.get("login", "")))
		self.add_button(row, _("View Organi&zations"), lambda e: show_organizations(self, self.profile.get("login", "")))
		self.add_button(row, _("View &Achievements and Badges"), self.on_achievements)
		self.add_button(row, _("Edit Sta&tus"), self.on_status)
		self.add_button(row, _("View Social &Media Links"), lambda e: show_social_links(self, self.profile.get("login", "")))
		self.add_button(row, _("Change &Username"), self.on_username)
		self.add_button(row, _("Edit &Name"), lambda e: self.edit("name", _("Name")))
		self.add_button(row, _("Edit &Bio"), lambda e: self.edit("bio", _("Bio"), True))
		self.add_button(row, _("Edit Compan&y"), lambda e: self.edit("company", _("Company")))
		self.add_button(row, _("Edit &Location"), lambda e: self.edit("location", _("Location")))
		self.add_button(row, _("Edit &Website"), lambda e: self.edit("blog", _("Website")))
		self.add_button(row, _("Edit &Email"), self.on_email)
		self.add_button(row, _("Edit Social Media Lin&ks"), self.on_edit_social)
		self.add_button(row, _("&Starred Repositories"), self.on_starred)
		self.add_button(row, _("&Followers"), lambda e: self.users("followers", _("Followers")))
		self.add_button(row, _("F&ollowing"), lambda e: self.users("following", _("Following")))
		self.add_button(row, _("Copy &Details"), lambda e: copy_to_clipboard(self.text.GetValue(), _("Profile details copied.")))
		self.add_button(row, _("Copy Lin&k"), self.on_copy_link)
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		self.layout(sizer, focus=self.text)
		self.load()

	def load(self):
		ui.message(_("Loading profile..."))

		def work():
			me = gh("GET", "/user")
			if not me.ok:
				return me
			stars = gh("GET", "/user/starred", params={"per_page": 1})
			fallback = len(stars.data) if stars.ok and isinstance(stars.data, list) else 0
			emails = gh("GET", "/user/emails")
			listed = emails.data if emails.ok and isinstance(emails.data, list) else []
			plan = ((me.data.get("plan") or {}).get("name") or "") if isinstance(me.data, dict) else ""
			extras = load_extras(me.data.get("login", "") if isinstance(me.data, dict) else "", plan)
			return Result(200, (me.data, last_page(stars.headers, fallback), listed, extras), {})

		def done(res):
			if not res.ok:
				self.text.SetValue(_("Could not load your profile.") + " " + res.message)
				ui.message(res.message)
				return
			self.profile, starred, emails, self.extras = res.data
			self.text.SetValue(profile_text(self.profile, starred, emails, self.extras))
			self.text.SetInsertionPoint(0)
			self.text.SetFocus()
			ui.message(_("Profile loaded"))

		self.run(work, done)

	def edit(self, key, label, multiline=False):
		new = prompt_text(self, _("Edit {label}").format(label=label), _("New value:"), self.profile.get(key) or "", multiline)
		if new is None:
			return

		def done(res):
			if res.ok:
				ui.message(_("{label} updated.").format(label=label))
				self.load()
			else:
				ui.message(_("Could not update {label}.").format(label=label) + " " + res.message)

		self.run(lambda: gh("PATCH", "/user", body={key: new.strip()}), done)

	def on_username(self, event):
		current = self.profile.get("login", "")
		if not current:
			ui.message(_("Your profile has not loaded yet."))
			return
		new = prompt_text(
			self, _("Change Username"), _("Your username is {name}. &New username you want:").format(name=current), current
		)
		if new is None:
			return
		new = new.strip().lstrip("@")
		if new == current:
			ui.message(_("That is already your username."))
			return
		if not valid_username(new):
			ui.message(_("Usernames may only contain letters, numbers and single hyphens, cannot start or end with a hyphen, and can be at most 39 characters."))
			return

		def done(res):
			case_only = new.lower() == current.lower()
			if res.code == 200 and not case_only:
				ui.message(_("The username {name} is already taken. Try another one.").format(name=new))
				return
			if res.code not in (404, 200):
				ui.message(_("Could not check the username.") + " " + res.message)
				return
			message = _("GitHub only allows a username to be changed on its website, so this add-on cannot do it directly. Open GitHub's account settings now? Look for 'Change username' on that page.\n\nNote: links to your old username will stop working, and your token stays valid.")
			head = _("Only the capitalisation changes ({old} to {new}).") if case_only else _("The username {new} appears to be available.")
			if confirm(self, head.format(old=current, new=new) + "\n\n" + message, _("Change Username"), yes=_("Open GitHub Settings")):
				copy_to_clipboard(new, _("Opening GitHub settings. {name} copied to the clipboard.").format(name=new))
				open_url("https://github.com/settings/admin")

		ui.message(_("Checking whether that username is free..."))
		self.run(lambda: gh("GET", f"/users/{q(new)}", auth=False), done)

	def on_email(self, event):
		ui.message(_("Checking your email visibility..."))

		def done(res):
			if not res.ok or not isinstance(res.data, list):
				ui.message(_("Could not read your email settings.") + " " + res.message + " " + _("This needs the user:email permission on your token."))
				return
			primary = next((e for e in res.data if e.get("primary")), None)
			if not primary:
				ui.message(_("No primary email address was found."))
				return
			address = primary.get("email", "")
			is_public = primary.get("visibility") == "public"
			message = (
				_("Your primary email address {email} is currently public. Everyone can see it on your profile. Make it private?")
				if is_public else
				_("Your primary email address {email} is currently private. Make it public so everyone can see it on your profile?")
			).format(email=address)
			label = _("Make &Private") if is_public else _("Make &Public")
			if not show_modal(EmailVisibilityDialog(self, message, label)) == wx.ID_OK:
				ui.message(_("Email visibility unchanged."))
				return
			target = "private" if is_public else "public"

			def changed(result):
				if result.ok:
					ui.message(_("Your email address is now private.") if target == "private" else _("Your email address is now public."))
					self.load()
				else:
					ui.message(_("Could not change email visibility.") + " " + result.message + " " + _("This needs the user:email permission on your token."))

			self.run(lambda: gh("PATCH", "/user/email/visibility", body={"visibility": target}), changed)

		self.run(lambda: gh("GET", "/user/emails"), done)

	def on_achievements(self, event):
		plan = (self.profile.get("plan") or {}).get("name") or ""
		show_achievements(self, self.profile.get("login", ""), plan)

	def on_edit_social(self, event):
		if not self.profile:
			ui.message(_("Your profile has not loaded yet."))
			return
		edit_social_links(self, self.extras.get("social"), self.load)

	def on_status(self, event):
		if not self.profile:
			ui.message(_("Your profile has not loaded yet."))
			return
		edit_status(self, self.extras.get("summary"), self.load)

	def on_copy_link(self, event):
		login = self.profile.get("login", "")
		link = self.profile.get("html_url") or (f"https://github.com/{login}" if login else "")
		if not link:
			ui.message(_("Your profile has not loaded yet."))
			return
		copy_to_clipboard(link, _("Link copied."))

	def on_starred(self, event):
		from .repos import show_repo_list
		show_repo_list(self, _("Starred Repositories"), "/user/starred", {"sort": "created"}, _("You have not starred any repositories."))

	def users(self, kind, title):
		show_user_list(self, self.profile.get("login", ""), kind, title)


def show_profile(parent=None):
	show_modal(ProfileDialog(parent))
	forget_identity()


def user_text(u, extras=None, starred=None):
	kind = u.get("type", "User")
	rows = [
		(_("Username"), u.get("login")),
		(_("Account type"), kind),
		(_("Name"), u.get("name") or _("not set")),
		(_("Email"), u.get("email") or _("not public")),
		(_("Bio"), u.get("bio") or u.get("description") or _("not set")),
		(_("Company"), u.get("company") or _("not set")),
		(_("Location"), u.get("location") or _("not set")),
		(_("Website"), u.get("blog") or _("not set")),
	]
	if u.get("twitter_username"):
		rows.append((_("X (Twitter) username"), u["twitter_username"]))
	if u.get("hireable") is not None:
		rows.append((_("Available for hire"), _("yes") if u["hireable"] else _("no")))
	rows += [
		(_("Public repositories"), u.get("public_repos", 0)),
		(_("Public gists"), u.get("public_gists", 0)),
		(_("Followers"), u.get("followers", 0)),
		(_("Following"), u.get("following", 0)),
	]
	if starred is not None:
		rows.append((_("Starred repositories"), starred))
	if extras is not None:
		rows += extra_rows(extras)
	rows += [
		(_("Account created"), format_datetime(u.get("created_at"))),
		(_("Profile link"), u.get("html_url")),
	]
	return "\n".join(f"{k}: {v}" for k, v in rows)


_STARGAZERS_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    stargazers(first: 100, after: $after, orderBy: {field: STARRED_AT, direction: DESC}) {
      nodes { login url }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


def stargazers_via_graphql(full_name, limit=2000):
	owner, _slash, name = full_name.partition("/")
	people, cursor = [], None
	while len(people) < limit:
		res = graphql(_STARGAZERS_QUERY, {"owner": owner, "name": name, "after": cursor})
		if not res.ok:
			return res
		block = ((res.data.get("repository") or {}).get("stargazers")) or {}
		for node in block.get("nodes") or []:
			if node and node.get("login"):
				people.append({"login": node["login"], "html_url": node.get("url") or f"https://github.com/{node['login']}"})
		info = block.get("pageInfo") or {}
		if not info.get("hasNextPage"):
			break
		cursor = info.get("endCursor")
	return Result(200, people, {})


def show_user_list(parent, username, kind, title, url=None, empty=None, expected=0):
	from .repos import show_repo_list
	path = url or f"/users/{q(username)}/{kind}"

	def fetch(page, selections):
		res = gh("GET", path, params={"per_page": items_per_page(), "page": page})
		if page == 1 and expected and res.ok and isinstance(res.data, list) and not res.data:
			res = gh("GET", path, params={"per_page": items_per_page(), "page": 1})
		if page == 1 and url and url.endswith("/stargazers") and (
			not res.ok or (expected and isinstance(res.data, list) and not res.data)
		):
			backup = stargazers_via_graphql(url[len("/repos/"):-len("/stargazers")])
			if backup.ok and backup.data:
				return Result(200, backup.data, {})
		if res.ok and isinstance(res.data, list):
			people = [u for u in res.data if isinstance(u, dict) and u.get("login")]
			return Result(res.code, people, res.headers)
		return res

	def repos(dlg, u):
		show_repo_list(dlg, _("{name}'s repositories").format(name=u["login"]), f"/users/{q(u['login'])}/repos", {"sort": "updated"})

	def profile(dlg, u):
		show_user(dlg, u["login"])

	states = {}

	def is_following(login):
		key = login.lower()
		if key in states:
			return states[key]
		if key == current_login().lower():
			states[key] = None
			return None
		code = gh("GET", f"/user/following/{q(login)}").code
		if code in (204, 404):
			states[key] = code == 204
		else:
			return None
		return states[key]

	def follow_label(u):
		if u is not None and states.get(u["login"].lower()):
			return _("Un&follow")
		return _("&Follow")

	def on_select(dlg, u):
		if not has_token() or u["login"].lower() in states:
			return
		login = u["login"]
		dlg.run(lambda: is_following(login), lambda _result: dlg.refresh_actions())

	def follow(dlg, u):
		if not has_token():
			ui.message(_("Set your token first to follow people."))
			return
		login = u["login"]

		def work():
			current = is_following(login)
			if current is None:
				return Result(0, "", {}), None, login.lower() == current_login().lower()
			res = gh("DELETE" if current else "PUT", f"/user/following/{q(login)}")
			return res, current, False

		def done(outcome):
			if not isinstance(outcome, tuple):
				ui.message(_("That did not work.") + " " + outcome.message)
				return
			res, was_following, is_me = outcome
			if was_following is None:
				if is_me:
					ui.message(_("That is your own account."))
				else:
					ui.message(_("Could not check whether you follow {name}.").format(name=login))
				return
			if res.ok:
				states[login.lower()] = not was_following
				ui.message(
					_("Unfollowed {name}.").format(name=login) if was_following
					else _("Now following {name}.").format(name=login)
				)
				dlg.refresh_actions()
			else:
				ui.message(_("That did not work.") + " " + res.message)

		dlg.run(work, done)

	actions = [
		(_("View &Profile"), profile),
		(_("&View Repositories"), repos),
		(follow_label, follow),
		(_("Open in &Browser"), lambda d, u: open_url(u.get("html_url"))),
	]
	show_modal(PagedListDialog(
		parent, title, fetch, lambda u: u["login"], actions, empty=empty or _("No users found."), on_select=on_select,
	))


class UserDialog(AccessibleDialog):

	def __init__(self, parent, login):
		super().__init__(parent, _("Profile: {name}").format(name=login), (600, 520))
		self.login, self.user = login, {}
		self.following = None
		self.is_me = False
		self._busy = False
		self.starred = None
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("Profile &details:")), 0, wx.ALL, PAD)
		self.text = wx.TextCtrl(self, value=_("Loading..."), style=wx.TE_MULTILINE | wx.TE_READONLY)
		sizer.Add(self.text, 1, wx.EXPAND | wx.ALL, PAD)
		row = wx.WrapSizer(wx.HORIZONTAL)
		self.extras = None
		self.btn_pinned = self.add_button(row, _("View &Pinned Repositories"), lambda e: show_pinned(self, self.login, own=False))
		self.btn_graph = self.add_button(row, _("View Contribution &Graph"), lambda e: show_contributions(self, self.login, own=False))
		self.btn_orgs = self.add_button(row, _("View Organi&zations"), lambda e: show_organizations(self, self.login, own=False))
		self.btn_badges = self.add_button(row, _("View &Achievements and Badges"), lambda e: show_achievements(self, self.login))
		self.btn_social = self.add_button(row, _("View Social &Media Links"), lambda e: show_social_links(self, self.login, own=False))
		self.add_button(row, _("&Repositories"), self.on_repos)
		self.btn_starred = self.add_button(row, _("Starred Repositor&ies"), self.on_starred)
		self.add_button(row, _("&Followers"), lambda e: show_user_list(self, self.login, "followers", _("Followers of {name}").format(name=self.login)))
		self.add_button(row, _("F&ollowing"), lambda e: show_user_list(self, self.login, "following", _("{name} is following").format(name=self.login)))
		self.btn_follow = self.add_button(row, _("Fol&low"), self.on_follow)
		self.btn_follow.Enable(False)
		self.add_button(row, _("Copy &Link"), lambda e: copy_to_clipboard(self.user.get("html_url", ""), _("Link copied.")))
		self.add_button(row, _("Open in &Browser"), lambda e: open_url(f"https://github.com/{self.login}"))
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		self.layout(sizer, focus=self.text)
		self.load()

	def load(self):
		ui.message(_("Loading profile..."))

		def work():
			jobs = [
				lambda: gh("GET", f"/users/{q(self.login)}"),
				lambda: load_extras(self.login, "", own=False),
				lambda: gh("GET", f"/users/{q(self.login)}/starred", params={"per_page": 1}),
			]
			if has_token():
				jobs += [current_login, lambda: gh("GET", f"/user/following/{q(self.login)}")]
			results = run_parallel(jobs)
			res = results[0]
			if not isinstance(res, Result):
				return Result(-9, "The profile could not be read", {})
			if res.ok and isinstance(res.data, dict) and res.data.get("type") == "User":
				self.extras = results[1] if isinstance(results[1], dict) else None
				stars = results[2]
				if isinstance(stars, Result) and stars.ok and isinstance(stars.data, list):
					self.starred = last_page(stars.headers, len(stars.data))
				if has_token() and len(results) > 4:
					self.is_me = str(results[3] or "").lower() == self.login.lower()
					if not self.is_me and isinstance(results[4], Result):
						code = results[4].code
						self.following = (code == 204) if code in (204, 404) else None
			return res

		def done(res):
			if not res.ok:
				self.text.SetValue(_("Could not load the profile.") + " " + res.message)
				ui.message(res.message)
				return
			self.user = res.data
			is_user = self.user.get("type") == "User"
			for button in (self.btn_pinned, self.btn_graph, self.btn_orgs, self.btn_badges, self.btn_social):
				button.Enable(is_user)
			self.btn_starred.Enable(is_user)
			self.text.SetValue(user_text(self.user, self.extras if is_user else None, self.starred if is_user else None))
			self.text.SetInsertionPoint(0)
			if self.following is not None:
				self.btn_follow.Enable(True)
				self._set_follow_label()
			self.text.SetFocus()
			ui.message(_("Profile loaded"))

		self.run(work, done)

	def _set_follow_label(self):
		self.btn_follow.SetLabel(_("Unfol&low") if self.following else _("Fol&low"))
		apply_access_keys(self)

	def on_repos(self, event):
		from .repos import show_repo_list
		show_repo_list(self, _("{name}'s repositories").format(name=self.login), f"/users/{q(self.login)}/repos", {"sort": "updated"})

	def on_starred(self, event):
		from .repos import show_repo_list
		show_repo_list(
			self, _("Starred by {name}").format(name=self.login), f"/users/{q(self.login)}/starred",
			{"sort": "created"}, _("{name} has not starred any repositories.").format(name=self.login),
		)

	def on_follow(self, event):
		if self._busy or self.following is None:
			return
		self._busy = True
		was_following = self.following
		method = "DELETE" if was_following else "PUT"

		def done(res):
			self._busy = False
			if res.ok:
				self.following = not was_following
				self._set_follow_label()
				ui.message(
					_("Now following {name}.").format(name=self.login) if self.following
					else _("Unfollowed {name}.").format(name=self.login)
				)
			else:
				ui.message(_("That did not work.") + " " + res.message)

		self.run(lambda: gh(method, f"/user/following/{q(self.login)}"), done)


def show_user(parent, login):
	show_modal(UserDialog(parent, login))


SETTINGS_URL = "https://github.com/settings"


def _need(permission):
	return " " + _("This needs a token with the {name} permission.").format(name=permission)


def _page_params(page, **extra):
	params = {"per_page": items_per_page(), "page": page}
	params.update(extra)
	return params


def _show_list(parent, title, fetch, label, actions, empty, info="", refresh=True, filter_box=True, menu_extra=None):
	show_modal(PagedListDialog(
		parent, title, fetch, label, actions, empty=empty, info=info, refresh=refresh,
		filter_box=filter_box, menu_extra=menu_extra,
	))


def _do(dlg, work, ok_message, fail_message, permission="", after=None):

	def done(res):
		if res.ok:
			ui.message(ok_message)
			if after:
				after()
			else:
				dlg.reload()
		else:
			ui.message(fail_message + " " + res.message + (_need(permission) if permission and res.code in (403, 404) else ""))

	dlg.run(work, done)


def edit_public_profile(parent):
	ui.message(_("Loading your profile settings..."))

	def work():
		me = gh("GET", "/user")
		if not me.ok:
			return me
		emails = gh("GET", "/user/emails")
		listed = emails.data if emails.ok and isinstance(emails.data, list) else []
		return Result(200, (me.data, listed), {})

	def done(res):
		if not res.ok:
			ui.message(_("Could not load your profile.") + " " + res.message)
			return
		profile, emails = res.data
		verified = [e["email"] for e in emails if e.get("verified") and e.get("email")]
		options = [_("Do not show my email address")] + verified
		current = profile.get("email") or ""
		selected = options.index(current) if current in options else 0
		values = ask_form(
			parent, _("Public Profile Settings"),
			[
				(_("&Name:"), "name", False, profile.get("name") or ""),
				(_("&Bio:"), "bio", True, profile.get("bio") or ""),
				(_("Compan&y:"), "company", False, profile.get("company") or ""),
				(_("&Location:"), "location", False, profile.get("location") or ""),
				(_("&Website:"), "blog", False, profile.get("blog") or ""),
				(_("&X (Twitter) username:"), "twitter_username", False, profile.get("twitter_username") or ""),
			],
			choices=[(_("Public &email address:"), "email", options, selected)] if emails else (),
			checks=[(_("Available for &hire"), "hireable", bool(profile.get("hireable")))],
			ok_label=_("&Save Settings"),
		)
		if values is None:
			return
		body = {}
		for key in ("name", "bio", "company", "location", "blog", "twitter_username"):
			new = (values.get(key) or "").strip()
			if new != (profile.get(key) or ""):
				body[key] = new
		if bool(values.get("hireable")) != bool(profile.get("hireable")):
			body["hireable"] = bool(values.get("hireable"))
		if emails:
			choice = options[values.get("email", 0)] if 0 <= values.get("email", 0) < len(options) else ""
			wanted = "" if choice == options[0] else choice
			if wanted != current:
				body["email"] = wanted
		if not body:
			ui.message(_("No changes to save."))
			return

		def saved(result):
			if result.ok:
				ui.message(_("Public profile settings saved."))
			else:
				ui.message(_("Could not save your profile settings.") + " " + result.message + _need("user"))

		ui.message(_("Saving..."))
		parent.run(lambda: gh("PATCH", "/user", body=body), saved)

	parent.run(work, done)


def email_label(e):
	parts = [e.get("email", "")]
	if e.get("primary"):
		parts.append(_("primary"))
	parts.append(_("verified") if e.get("verified") else _("not verified"))
	if e.get("visibility"):
		parts.append(_("public") if e.get("visibility") == "public" else _("private"))
	return ", ".join(parts)


def show_emails(parent):
	def fetch(page, selections):
		return gh("GET", "/user/emails", params=_page_params(page))

	def add(dlg, _item):
		address = ask_form(dlg, _("Add Email Address"), [(_("&Email address to add:"), "email", False, "", True)], ok_label=_("&Add"))
		if not address:
			return
		new = address["email"].strip()
		_do(dlg, lambda: gh("POST", "/user/emails", body={"emails": [new]}),
			_("{email} added. GitHub sent a message to that address: open it to verify the address.").format(email=new),
			_("Could not add the email address."), "user:email")

	def delete(dlg, e):
		if e.get("primary"):
			ui.message(_("The primary email address cannot be deleted. Make another address primary on GitHub first."))
			return
		if confirm(dlg, _("Delete the email address {email}?").format(email=e["email"]), _("Delete Email Address"), warning=True, default_no=True):
			_do(dlg, lambda: gh("DELETE", "/user/emails", body={"emails": [e["email"]]}),
				_("Email address deleted."), _("Could not delete the email address."), "user:email")

	def visibility(dlg, e):
		if not e.get("primary"):
			ui.message(_("GitHub lets you choose the visibility of the primary email address only."))
			return
		target = "private" if e.get("visibility") == "public" else "public"
		_do(dlg, lambda: gh("PATCH", "/user/email/visibility", body={"visibility": target}),
			_("Your primary email address is now {state}.").format(state=_(target)),
			_("Could not change the email visibility."), "user:email")

	actions = [
		(_("&Add Email"), add, False),
		(_("&Delete Email"), delete),
		(_("Make Primary Public or Pri&vate"), visibility),
		(_("Make &Primary on GitHub"), lambda d, e: open_url(SETTINGS_URL + "/emails")),
		(_("&Copy Address"), lambda d, e: copy_to_clipboard(e.get("email", ""), _("Address copied."))),
	]
	_show_list(parent, _("Email Addresses"), fetch, email_label, actions,
		_("You have no email addresses."),
		_("Making another address primary and the options 'Keep my email addresses private' and 'Block command line pushes that expose my email' are only available on GitHub's website. Use Make Primary on GitHub."))


def _key_kinds():
	return {
		"ssh": {
			"title": _("SSH Keys"), "path": "/user/keys", "permission": "write:public_key",
			"label": lambda k: _("{title}, {type}, added {date}").format(
				title=k.get("title") or _("untitled"), type=(k.get("key") or "").split(" ")[0] or _("key"),
				date=format_datetime(k.get("created_at"))),
			"fields": [(_("&Title:"), "title", False, "", True), (_("&Key (starts with ssh-ed25519, ssh-rsa or ecdsa-):"), "key", True, "", True)],
			"body": lambda v: {"title": v["title"].strip(), "key": v["key"].strip()},
			"copy": lambda k: k.get("key", ""),
			"empty": _("You have no SSH keys."),
		},
		"signing": {
			"title": _("SSH Signing Keys"), "path": "/user/ssh_signing_keys", "permission": "admin:ssh_signing_key",
			"label": lambda k: _("{title}, {type}, added {date}").format(
				title=k.get("title") or _("untitled"), type=(k.get("key") or "").split(" ")[0] or _("key"),
				date=format_datetime(k.get("created_at"))),
			"fields": [(_("&Title:"), "title", False, "", True), (_("&Key (starts with ssh-ed25519, ssh-rsa or ecdsa-):"), "key", True, "", True)],
			"body": lambda v: {"title": v["title"].strip(), "key": v["key"].strip()},
			"copy": lambda k: k.get("key", ""),
			"empty": _("You have no SSH signing keys."),
		},
		"gpg": {
			"title": _("GPG Keys"), "path": "/user/gpg_keys", "permission": "admin:gpg_key",
			"label": lambda k: _("{name}, key ID {id}, {emails}, added {date}").format(
				name=k.get("name") or _("unnamed"), id=k.get("key_id", ""),
				emails=", ".join(e.get("email", "") for e in (k.get("emails") or [])) or _("no email"),
				date=format_datetime(k.get("created_at"))),
			"fields": [(_("&Name (optional):"), "name", False, ""), (_("&Public key (the text that starts with -----BEGIN PGP PUBLIC KEY BLOCK-----):"), "key", True, "", True)],
			"body": lambda v: {"name": v["name"].strip(), "armored_public_key": v["key"].strip()},
			"copy": lambda k: k.get("public_key", "") or k.get("key_id", ""),
			"empty": _("You have no GPG keys."),
		},
	}


def show_keys(parent, kind):
	cfg = _key_kinds()[kind]

	def fetch(page, selections):
		return gh("GET", cfg["path"], params=_page_params(page))

	def add(dlg, _item):
		values = ask_form(dlg, _("Add to {title}").format(title=cfg["title"]), cfg["fields"], ok_label=_("&Add Key"))
		if not values:
			return
		body = cfg["body"](values)
		_do(dlg, lambda: gh("POST", cfg["path"], body=body), _("Key added."), _("Could not add the key."), cfg["permission"])

	def delete(dlg, k):
		if confirm(dlg, _("Delete this key? Anything that uses it will stop working."), _("Delete Key"), warning=True, default_no=True):
			_do(dlg, lambda: gh("DELETE", f"{cfg['path']}/{k['id']}"), _("Key deleted."), _("Could not delete the key."), cfg["permission"])

	actions = [
		(_("&Copy Key"), lambda d, k: copy_to_clipboard(cfg["copy"](k), _("Key copied."))),
		(_("&Add Key"), add, False),
		(_("&Delete Key"), delete),
	]
	_show_list(parent, cfg["title"], fetch, cfg["label"], actions, cfg["empty"])


def show_blocked_users(parent):

	def fetch(page, selections):
		return gh("GET", "/user/blocks", params=_page_params(page))

	def block(dlg, _item):
		values = ask_form(dlg, _("Block User"), [(_("&User name to block:"), "name", False, "", True)], ok_label=_("&Block"))
		if not values:
			return
		name = values["name"].strip().lstrip("@")
		_do(dlg, lambda: gh("PUT", f"/user/blocks/{q(name)}"),
			_("{name} is now blocked.").format(name=name), _("Could not block {name}.").format(name=name), "user")

	def unblock(dlg, u):
		_do(dlg, lambda: gh("DELETE", f"/user/blocks/{q(u['login'])}"),
			_("{name} is unblocked.").format(name=u["login"]), _("Could not unblock."), "user")

	actions = [
		(_("Open &Profile"), lambda d, u: show_user(d, u["login"])),
		(_("&Block User"), block, False),
		(_("&Unblock"), unblock),
	]
	_show_list(parent, _("Blocked Users"), fetch, lambda u: u.get("login", ""), actions, _("You have not blocked anybody."))


_LIMITS = ("", "existing_users", "contributors_only", "collaborators_only")
_EXPIRIES = ("one_day", "three_days", "one_week", "one_month", "six_months")


def edit_interaction_limits(parent):
	ui.message(_("Loading..."))

	def done(res):
		if not res.ok:
			ui.message(_("Could not read your interaction limit.") + " " + res.message + _need("user"))
			return
		data = res.data if isinstance(res.data, dict) else {}
		limit = data.get("limit") or ""
		if limit:
			intro = _("Currently only {who} can interact with your public repositories, until {when}.").format(
				who={"existing_users": _("existing users"), "contributors_only": _("prior contributors"), "collaborators_only": _("collaborators")}.get(limit, limit),
				when=format_datetime(data.get("expires_at")))
		else:
			intro = _("Currently there is no temporary interaction limit.")
		values = ask_form(
			parent, _("Temporary Interaction Limits"), [],
			choices=[
				(_("Who can &interact with your public repositories:"), "limit",
					[_("Everyone (remove the limit)"), _("Existing users"), _("Prior contributors"), _("Collaborators only")],
					_LIMITS.index(limit) if limit in _LIMITS else 0),
				(_("For how &long:"), "expiry", [_("24 hours"), _("3 days"), _("7 days"), _("1 month"), _("6 months")], 0),
			],
			ok_label=_("&Apply"), intro=intro + " " + _("Limits end by themselves after the time you choose."),
		)
		if values is None:
			return
		chosen = _LIMITS[values["limit"]]

		def applied(result):
			if result.ok:
				ui.message(_("Interaction limit removed.") if not chosen else _("Interaction limit set."))
			else:
				ui.message(_("Could not change the interaction limit.") + " " + result.message + _need("repo"))

		if chosen:
			parent.run(lambda: gh("PUT", "/user/interaction-limits", body={"limit": chosen, "expiry": _EXPIRIES[values["expiry"]]}), applied)
		else:
			parent.run(lambda: gh("DELETE", "/user/interaction-limits"), applied)

	parent.run(lambda: gh("GET", "/user/interaction-limits"), done)


def show_org_memberships(parent):
	def fetch(page, selections):
		res = gh("GET", "/user/memberships/orgs", params=_page_params(page))
		if not res.ok or not isinstance(res.data, list):
			return res
		login = current_login()
		public = gh("GET", f"/users/{q(login)}/orgs", params={"per_page": 100}) if login else None
		names = {o.get("login", "").lower() for o in (public.data if public and public.ok and isinstance(public.data, list) else [])}
		for m in res.data:
			m["_public"] = (m.get("organization") or {}).get("login", "").lower() in names
			m["_me"] = login
		return res

	def label(m):
		org = (m.get("organization") or {}).get("login", "")
		parts = [org, m.get("role", "")]
		if m.get("state") == "pending":
			parts.append(_("invitation waiting"))
		else:
			parts.append(_("membership is public") if m.get("_public") else _("membership is private"))
		return ", ".join(p for p in parts if p)

	def org(m):
		return (m.get("organization") or {}).get("login", "")

	def make_public(dlg, m):
		_do(dlg, lambda: gh("PUT", f"/orgs/{q(org(m))}/public_members/{q(m['_me'])}"),
			_("Your membership of {org} is now public.").format(org=org(m)), _("Could not change it."), "user")

	def make_private(dlg, m):
		_do(dlg, lambda: gh("DELETE", f"/orgs/{q(org(m))}/public_members/{q(m['_me'])}"),
			_("Your membership of {org} is now private.").format(org=org(m)), _("Could not change it."), "user")

	def accept(dlg, m):
		if m.get("state") != "pending":
			ui.message(_("There is no invitation waiting for this organization."))
			return
		_do(dlg, lambda: gh("PATCH", f"/user/memberships/orgs/{q(org(m))}", body={"state": "active"}),
			_("You joined {org}.").format(org=org(m)), _("Could not accept the invitation."), "user")

	def leave(dlg, m):
		if confirm(dlg, _("GitHub only lets you leave an organization on its website. Open the organization's people page now?"), _("Leave Organization"), yes=_("Open People Page")):
			open_url(f"https://github.com/orgs/{q(org(m))}/people")

	actions = [
		(_("Make Membership &Public"), make_public),
		(_("Make Membership Pri&vate"), make_private),
		(_("Accept &Invitation"), accept),
		(_("&Leave Organization"), leave),
		(_("Open in &Browser"), lambda d, m: open_url(f"https://github.com/{q(org(m))}")),
	]
	_show_list(parent, _("Organization Memberships"), fetch, label, actions, _("You are not a member of any organization."))


def show_repo_invitations(parent):
	def fetch(page, selections):
		return gh("GET", "/user/repository_invitations", params=_page_params(page))

	def label(i):
		repo = (i.get("repository") or {}).get("full_name", "")
		who = (i.get("inviter") or {}).get("login", "")
		return _("{repo}, invited by {who}, permission {perm}").format(repo=repo, who=who, perm=i.get("permissions", ""))

	actions = [
		(_("&Accept"), lambda d, i: _do(d, lambda: gh("PATCH", f"/user/repository_invitations/{i['id']}"),
			_("Invitation accepted."), _("Could not accept the invitation."), "repo")),
		(_("&Decline"), lambda d, i: _do(d, lambda: gh("DELETE", f"/user/repository_invitations/{i['id']}"),
			_("Invitation declined."), _("Could not decline the invitation."), "repo")),
		(_("Open in &Browser"), lambda d, i: open_url((i.get("repository") or {}).get("html_url"))),
	]
	_show_list(parent, _("Repository Invitations"), fetch, label, actions, _("You have no repository invitations."))


def show_watching(parent):
	from .repos import open_repo, permissions
	from .repos import show_issues, show_pulls

	def _open(dlg, r):
		open_repo(dlg, r["full_name"])

	def _issues(dlg, r):
		show_issues(dlg, r["full_name"], permissions(r)[0])

	def _pulls(dlg, r):
		branch = r.get("default_branch", "")
		show_pulls(dlg, r["full_name"], branch, branch, permissions(r)[0])

	def fetch(page, selections):
		return gh("GET", "/user/subscriptions", params=_page_params(page))

	def unwatch(dlg, r):
		if confirm(dlg, _("Stop watching {name}?").format(name=r["full_name"]), _("Unwatch"), default_no=True):
			_do(dlg, lambda: gh("DELETE", f"/repos/{r['full_name']}/subscription"), _("You no longer watch it."), _("Could not unwatch."), "notifications")

	actions = [
		(_("&Open Repository"), lambda d, r: _open(d, r)),
		(_("&Issues"), lambda d, r: _issues(d, r)),
		(_("&Pull Requests"), lambda d, r: _pulls(d, r)),
		(_("Open in &Browser"), lambda d, r: open_url(r.get("html_url"))),
		(_("&Unwatch"), unwatch),
	]
	_show_list(parent, _("Watched Repositories"), fetch, lambda r: r.get("full_name", ""), actions,
		_("You are not watching any repository."))


def show_codespaces_secrets(parent):
	def fetch(page, selections):
		res = gh("GET", "/user/codespaces/secrets", params=_page_params(page))
		if res.ok and isinstance(res.data, dict):
			return Result(res.code, res.data.get("secrets", []), res.headers)
		return res

	def label(s):
		return _("{name}, updated {date}, for {who}").format(
			name=s.get("name", ""), date=format_datetime(s.get("updated_at")), who=s.get("visibility", ""))

	def delete(dlg, s):
		if confirm(dlg, _("Delete the secret {name}?").format(name=s["name"]), _("Delete Secret"), warning=True, default_no=True):
			_do(dlg, lambda: gh("DELETE", f"/user/codespaces/secrets/{q(s['name'])}"), _("Secret deleted."), _("Could not delete the secret."), "codespace:secrets")

	actions = [
		(_("&Delete Secret"), delete),
		(_("&Add or Change Secrets on GitHub"), lambda d, s: open_url(SETTINGS_URL + "/codespaces"), False),
	]
	_show_list(parent, _("Codespaces Secrets"), fetch, label, actions, _("You have no Codespaces secrets."),
		_("Secret values are never shown. Adding a secret needs encryption that NVDA does not have, so use Add or Change Secrets on GitHub."))


def show_account_overview(parent):
	ui.message(_("Loading..."))

	def done(res):
		if not res.ok or not isinstance(res.data, dict):
			ui.message(_("Could not load your account.") + " " + res.message)
			return
		p = res.data
		plan = p.get("plan") or {}
		two = p.get("two_factor_authentication")
		rows = [
			(_("Username"), p.get("login")),
			(_("Account type"), p.get("type", "User")),
			(_("GitHub plan"), (plan.get("name") or _("free")).capitalize()),
			(_("Two-factor authentication"), _("on") if two else _("off") if two is not None else _("unknown")),
			(_("Disk space used"), _("{size} megabytes").format(size=round((p.get("disk_usage") or 0) / 1024.0, 1))),
			(_("Disk space in your plan"), _("{size} megabytes").format(size=round((plan.get("space") or 0) / 1024.0, 1))),
			(_("Private repositories you own"), p.get("owned_private_repos", 0)),
			(_("Private repositories in your plan"), plan.get("private_repos", _("unknown"))),
			(_("Collaborators allowed on private repositories"), plan.get("collaborators", _("unknown"))),
			(_("Public repositories"), p.get("public_repos", 0)),
			(_("Account created"), format_datetime(p.get("created_at"))),
			(_("Last changed"), format_datetime(p.get("updated_at"))),
			(_("GitHub staff account"), _("yes") if p.get("site_admin") else _("no")),
		]
		text = "\n".join(f"{k}: {v}" for k, v in rows)
		show_modal(TextViewDialog(
			parent, _("Account Overview"), text, label=_("Account &details:"),
			buttons=[
				(_("Copy &Details"), lambda d: copy_to_clipboard(text, _("Account details copied."))),
				(_("&Billing and Plans on GitHub"), lambda d: open_url(SETTINGS_URL + "/billing")),
				(_("&Security Settings on GitHub"), lambda d: open_url(SETTINGS_URL + "/security")),
			]))

	parent.run(lambda: gh("GET", "/user"), done)


def show_rate_limit(parent):
	ui.message(_("Loading..."))

	def done(res):
		if not res.ok or not isinstance(res.data, dict):
			ui.message(_("Could not read the limits.") + " " + res.message)
			return
		lines = [_("How many requests this add-on may still send to GitHub:")]
		for name, info in sorted((res.data.get("resources") or {}).items()):
			reset = datetime.fromtimestamp(info.get("reset", 0)).strftime("%I:%M %p") if info.get("reset") else "-"
			lines.append(_("{name}: {left} of {total} left, resets at {when}").format(
				name=name, left=info.get("remaining", 0), total=info.get("limit", 0), when=reset))
		text = "\n".join(lines)
		show_modal(TextViewDialog(parent, _("API Limits"), text, label=_("&Limits:"),
			buttons=[(_("Copy &Details"), lambda d: copy_to_clipboard(text, _("Copied.")))]))

	parent.run(lambda: gh("GET", "/rate_limit"), done)


def website_pages():
	return [
		(_("Public profile (pronouns, profile picture, README)"), "/profile"),
		(_("Account: change username, export, delete account"), "/admin"),
		(_("Appearance: theme and display"), "/appearance"),
		(_("Accessibility: motion, keyboard shortcuts, link underlines"), "/accessibility"),
		(_("Notifications: where and how you are notified"), "/notifications"),
		(_("Billing and plans"), "/billing"),
		(_("Emails: primary address and privacy options"), "/emails"),
		(_("Password and authentication: password, two-factor, passkeys"), "/security"),
		(_("Sessions: devices signed in"), "/sessions"),
		(_("SSH and GPG keys"), "/keys"),
		(_("Organizations"), "/organizations"),
		(_("Enterprises"), "/enterprises"),
		(_("Moderation: blocked users, interaction limits, code review limits"), "/moderation/blocks"),
		(_("Repositories you can access"), "/repositories"),
		(_("Codespaces"), "/codespaces"),
		(_("Packages"), "/packages"),
		(_("GitHub Copilot"), "/copilot"),
		(_("Pages"), "/pages"),
		(_("Saved replies"), "/replies"),
		(_("Security and analysis"), "/security_analysis"),
		(_("Authorized OAuth apps and installed GitHub Apps"), "/applications"),
		(_("Scheduled reminders"), "/reminders"),
		(_("Security log"), "/security-log"),
		(_("Sponsorship log"), "/sponsors-log"),
		(_("Developer settings: GitHub Apps, OAuth apps, personal access tokens"), "/apps"),
		(_("Personal access tokens"), "/tokens"),
		(_("Education benefits"), "/education/benefits"),
	]


def show_website_pages(parent):
	items = [{"title": title, "url": SETTINGS_URL + path} for title, path in website_pages()]
	actions = [
		(_("&Open"), lambda d, i: open_url(i["url"])),
	]
	def copy_link(dlg):
		item = dlg.selected()
		if item is None:
			ui.message(_("Select an item first."))
			return
		copy_to_clipboard(item["url"], _("Link copied."))

	_show_list(parent, _("More Settings on GitHub.com"), local_fetch(items, per_page=100), lambda i: i["title"], actions, _("No pages."),
		_("These settings can only be changed on GitHub's website. Enter opens the page in your browser."),
		filter_box=False, menu_extra=[(_("Copy Link"), copy_link)])


class SettingsMenuDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("GitHub Settings"), (520, 560), resizable=False)
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("&Settings:")), 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
		p = self
		self.entries = [
			(_("Public Profile"), lambda: edit_public_profile(p)),
			(_("Account Overview and Plan"), lambda: show_account_overview(p)),
			(_("Email Addresses"), lambda: show_emails(p)),
			(_("SSH Keys"), lambda: show_keys(p, "ssh")),
			(_("SSH Signing Keys"), lambda: show_keys(p, "signing")),
			(_("GPG Keys"), lambda: show_keys(p, "gpg")),
			(_("Organization Memberships"), lambda: show_org_memberships(p)),
			(_("Repository Invitations"), lambda: show_repo_invitations(p)),
			(_("Blocked Users"), lambda: show_blocked_users(p)),
			(_("Temporary Interaction Limits"), lambda: edit_interaction_limits(p)),
			(_("Watched Repositories"), lambda: show_watching(p)),
			(_("Codespaces Secrets"), lambda: show_codespaces_secrets(p)),
			(_("API Limits"), lambda: show_rate_limit(p)),
			(_("More Settings on GitHub.com"), lambda: show_website_pages(p)),
		]
		self.listbox = wx.ListBox(self, choices=[label for label, _action in self.entries], size=(480, 380))
		self.listbox.SetSelection(0)
		self.listbox.enter_action = self.choose
		self.listbox.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.choose())
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, 8)
		sizer.Add(self.close_button(_("&Back")), 0, wx.ALIGN_RIGHT | wx.ALL, 8)
		self.layout(sizer, fit=True, focus=self.listbox)

	def choose(self):
		index = self.listbox.GetSelection()
		if index != wx.NOT_FOUND:
			self.entries[index][1]()


def show_settings_menu(parent):
	show_modal(SettingsMenuDialog(parent))
