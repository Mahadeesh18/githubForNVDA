import addonHandler
import api
import base64
import codecs
import config
import ctypes
import globalVars
import gui
import io
import json
import os
import queueHandler
import re
import requests
import threading
import time
import traceback
import sys
import logging
import tones
import ui
import webbrowser
import wx
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from logHandler import log


addonHandler.initTranslation()

DATA_FOLDER = os.path.join(str(globalVars.appArgs.configPath), "githubForNVDA")
LOG_FOLDER = os.path.join(DATA_FOLDER, "logs")
LANGUAGE_FILE = os.path.join(DATA_FOLDER, "language.txt")


def _move_old_folder():
	old = os.path.join(str(globalVars.appArgs.configPath), "github_for_nvda")
	if not os.path.isdir(old):
		return
	try:
		if not os.path.exists(DATA_FOLDER):
			os.rename(old, DATA_FOLDER)
			return
		for name in os.listdir(old):
			if not os.path.exists(os.path.join(DATA_FOLDER, name)):
				os.rename(os.path.join(old, name), os.path.join(DATA_FOLDER, name))
		if not os.listdir(old):
			os.rmdir(old)
	except OSError:
		log.error("GitHub for NVDA: the old data folder could not be moved", exc_info=True)


_move_old_folder()


def _move_language_file():
	old = os.path.join(str(globalVars.appArgs.configPath), "githubForNVDA_language.txt")
	if not os.path.isfile(old):
		return
	try:
		os.makedirs(DATA_FOLDER, exist_ok=True)
		if os.path.exists(LANGUAGE_FILE):
			os.remove(old)
		else:
			os.rename(old, LANGUAGE_FILE)
	except OSError:
		log.error("GitHub for NVDA: the language file could not be moved", exc_info=True)


_move_language_file()


LANGUAGES = [("en", "English"), ("ta", "தமிழ்")]


def chosen_language():
	try:
		with open(LANGUAGE_FILE, encoding="utf-8") as f:
			return f.read().strip() or "en"
	except OSError:
		return "en"


def save_language(code):
	try:
		os.makedirs(DATA_FOLDER, exist_ok=True)
		with open(LANGUAGE_FILE, "w", encoding="utf-8") as f:
			f.write(code)
	except OSError:
		log.error("GitHub for NVDA: the language could not be saved", exc_info=True)


def _load_words():
	path = os.path.join(os.path.dirname(__file__), "languages", chosen_language() + ".json")
	try:
		with open(path, encoding="utf-8") as f:
			return json.load(f)
	except (OSError, ValueError):
		return {}


_nvda_words = _
_words = {}


_retranslators = []


def apply_language():
	_words.clear()
	_words.update(_load_words())
	for rebuild in _retranslators:
		rebuild()
	log.info("GitHub for NVDA: language %s, %d texts loaded" % (chosen_language(), len(_words)))


apply_language()


def _(text):
	return _words.get(text) or _nvda_words(text)


_log_lock = threading.Lock()


def diary(message, problem=False):
	try:
		if not get_pref("detailedLogOn"):
			return
	except Exception:
		log.debugWarning("GitHub for NVDA: log setting not ready", exc_info=True)
	try:
		now = time.localtime()
		day = time.strftime("%Y-%m-%d", now)
		line = "%s  %s%s\n" % (time.strftime("%I:%M:%S %p", now), "PROBLEM: " if problem else "", message)
		with _log_lock:
			if not os.path.isdir(LOG_FOLDER):
				os.makedirs(LOG_FOLDER)
			names = ["All activity %s.txt" % day] + (["Problems %s.txt" % day] if problem else [])
			for name in names:
				with open(os.path.join(LOG_FOLDER, name), "a", encoding="utf-8") as f:
					f.write(line)
	except Exception:
		log.debugWarning("GitHub for NVDA: could not write the log file", exc_info=True)


def clean_old_logs(days=14):
	try:
		for name in os.listdir(LOG_FOLDER):
			path = os.path.join(LOG_FOLDER, name)
			if name.startswith(("All activity ", "Problems ")) and time.time() - os.path.getmtime(path) > days * 86400:
				os.remove(path)
	except OSError:
		pass


def open_log_folder():
	diary("You opened the log folder.")
	os.makedirs(LOG_FOLDER, exist_ok=True)
	os.startfile(LOG_FOLDER)


_HERE = os.path.dirname(os.path.abspath(__file__))
_PLUMBING = {"gh", "_gh", "cached_get", "gh_paged", "_get", "_need", "_send", "where_in_code", "diary"}


def _place(filename, line, function):
	return "file %s, line %d, in %s" % (os.path.basename(filename), line, function)


def where_in_code():
	frame = sys._getframe(1)
	while frame:
		code = frame.f_code
		if os.path.abspath(code.co_filename).startswith(_HERE) and code.co_name not in _PLUMBING:
			return _place(code.co_filename, frame.f_lineno, code.co_name)
		frame = frame.f_back
	return "not known"


def trace_lines(error):
	found = [f for f in traceback.extract_tb(error.__traceback__) if os.path.abspath(f.filename).startswith(_HERE)]
	return "".join("\n      Where: " + _place(f.filename, f.lineno, f.name) for f in found)


class ProblemRecorder(logging.Handler):
	def emit(self, record):
		try:
			if not os.path.abspath(record.pathname).startswith(_HERE):
				return
			text = "%s\n      Where: %s" % (record.getMessage(), _place(record.pathname, record.lineno, record.funcName))
			if record.exc_info and record.exc_info[1]:
				error = record.exc_info[1]
				text += "\n      Error: %s: %s%s" % (type(error).__name__, error, trace_lines(error))
			diary(text, True)
		except Exception:
			self.handleError(record)


problem_recorder = ProblemRecorder(logging.ERROR)


def request_story(method, path, code):
	"""A GitHub request in plain English, and whether it is a problem."""
	doing = {"GET": "read", "POST": "create or send", "PUT": "save", "PATCH": "change", "DELETE": "delete"}.get(method, method)
	what = "Asked GitHub to %s something (%s)." % (doing, path)
	if 200 <= code < 300 or (code == 404 and method == "GET"):
		return what + (" It worked." if code != 404 else " GitHub says it does not exist."), False
	reasons = {
		0: "GitHub could not be reached. Check your internet connection.",
		401: "Your sign in is no longer valid. Sign in again in the add-on settings.",
		403: "GitHub refused. You may not have permission, an organization may not have allowed this app, "
			"or you asked too many times. Wait a few minutes and try again.",
		404: "GitHub could not find it. It may be deleted, private, or your account may not have access.",
		409: "It clashes with a change made by someone else. Refresh and try again.",
		422: "GitHub did not accept what was entered. Check the text you typed.",
	}
	reason = reasons.get(code, "GitHub has a temporary problem. Try again later." if code >= 500 else "The request failed.")
	return "%s It did not work. Reason: %s (Code %s)" % (what, reason, code), True


def format_size(num):
	try:
		value = float(num or 0)
	except (TypeError, ValueError):
		value = 0.0
	if value < 1024:
		count = int(value)
		return _("1 byte") if count == 1 else _("{count} bytes").format(count=count)
	for unit in ("KB", "MB", "GB"):
		value /= 1024
		if value < 1024 or unit == "GB":
			return f"{value:.1f} {unit}"
	return f"{value:.1f} GB"


def format_date(iso_str):
	return (iso_str or "")[:10] or _("unknown")


def format_datetime(iso_str):
	if not iso_str:
		return _("unknown")
	try:
		moment = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ")
	except ValueError:
		return str(iso_str)
	return moment.strftime("%d %B %Y at %I:%M %p")


def truncate(text, limit, note=""):
	text = text or ""
	if len(text) <= limit:
		return text
	return text[:limit] + note


def tail(text, limit, note=""):
	text = text or ""
	if len(text) <= limit:
		return text
	return note + text[-limit:]


_RESERVED_NAMES = {
	"CON", "PRN", "AUX", "NUL",
	*(f"COM{i}" for i in range(1, 10)),
	*(f"LPT{i}" for i in range(1, 10)),
}


def safe_filename(name):
	name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip(" .")
	if not name:
		return "download"
	if name.split(".")[0].upper() in _RESERVED_NAMES:
		name = "_" + name
	return name


def unique_path(folder, name):
	base, ext = os.path.splitext(name)
	path = os.path.join(folder, name)
	n = 1
	while os.path.exists(path):
		path = os.path.join(folder, f"{base} ({n}){ext}")
		n += 1
	return path


GitHubRef = namedtuple("GitHubRef", "kind owner repo number rest")
GitHubRef.full_name = property(lambda self: f"{self.owner}/{self.repo}" if self.repo else self.owner)

RESERVED_OWNERS = frozenset({
	"about", "apps", "codespaces", "collections", "contact", "customer-stories", "events", "explore",
	"features", "issues", "login", "logout", "marketplace", "new", "notifications", "orgs", "pricing",
	"pulls", "search", "security", "sessions", "settings", "signup", "site", "sponsors", "topics",
	"trending", "users", "enterprise", "organizations", "readme", "team", "git-guides",
})

_NAME = r"[A-Za-z0-9_.-]+"


def _clean_repo_name(name):
	return re.sub(r"\.git$", "", name)


def parse_github_link(text):
	text = (text or "").strip().strip("<>\"'")
	if not text:
		return None
	ssh = re.fullmatch(rf"git@github\.com:({_NAME})/({_NAME})", text)
	if ssh:
		return GitHubRef("repo", ssh.group(1), _clean_repo_name(ssh.group(2)), None, ())
	web = re.match(r"(?:git\+)?(?:https?://)?(?:www\.)?github\.com/([^?#\s]*)", text, re.IGNORECASE)
	if web:
		parts = [p for p in web.group(1).split("/") if p]
	else:
		bare = re.fullmatch(rf"({_NAME})/({_NAME})", text)
		if not bare:
			return None
		parts = [bare.group(1), bare.group(2)]
	if not parts:
		return None
	owner = parts[0]
	if owner.lower() in RESERVED_OWNERS or not re.fullmatch(_NAME, owner):
		return None
	if len(parts) == 1:
		return GitHubRef("user", owner, "", None, ())
	repo = _clean_repo_name(parts[1])
	if not repo or repo in (".", ".."):
		return None
	section = parts[2].lower() if len(parts) > 2 else ""
	tail_parts = tuple(parts[3:])
	if section in ("issues", "pull", "pulls") and tail_parts and tail_parts[0].isdigit():
		kind = "issue" if section == "issues" else "pull"
		return GitHubRef(kind, owner, repo, int(tail_parts[0]), ())
	if section == "commit" and tail_parts:
		return GitHubRef("commit", owner, repo, tail_parts[0], ())
	if section in ("blob", "tree") and tail_parts:
		return GitHubRef(section, owner, repo, None, tail_parts)
	if section == "actions" and len(tail_parts) >= 2 and tail_parts[0] == "runs" and tail_parts[1].isdigit():
		return GitHubRef("run", owner, repo, int(tail_parts[1]), ())
	return GitHubRef("repo", owner, repo, None, ())


def parse_repo_reference(text):
	ref = parse_github_link(text)
	if ref and ref.kind != "user":
		return ref.full_name
	return None


def repo_from_api_url(url):
	match = re.search(r"/repos/([^/]+/[^/?#]+)", url or "")
	return match.group(1) if match else ""


def parse_link_header(header):
	links = {}
	for match in re.finditer(r'<([^>]+)>\s*;\s*rel="([^"]+)"', header or ""):
		links[match.group(2)] = match.group(1)
	return links


def has_next_page(headers):
	return "next" in parse_link_header((headers or {}).get("Link", ""))


def last_page(headers, fallback=None):
	url = parse_link_header((headers or {}).get("Link", "")).get("last")
	if url:
		match = re.search(r"[?&]page=(\d+)", url)
		if match:
			return int(match.group(1))
	return fallback


def error_text(code, data=None, headers=None):
	headers = headers or {}
	detail = ""
	if isinstance(data, dict):
		detail = str(data.get("message") or "")
		errors = data.get("errors")
		if isinstance(errors, list) and errors:
			parts = []
			for item in errors:
				if isinstance(item, dict):
					parts.append(str(item.get("message") or item.get("code") or item))
				else:
					parts.append(str(item))
			detail = (detail + ": " + "; ".join(parts)).strip(": ")
	elif isinstance(data, str) and code in (0, -2, -9):
		detail = data
	if code == -2:
		return detail or _("A file on this computer could not be read or written.")
	if code == -9:
		return (
			_("Something unexpected went wrong inside the add-on.")
			+ (" " + _("Reason: {reason}.").format(reason=truncate(detail, 160).rstrip(".")) if detail else "")
			+ " " + _("The NVDA log has the details; please report it to the developer.")
		)
	if code == 0:
		lowered = detail.lower()
		if "timed out" in lowered or "timeout" in lowered:
			return _("GitHub did not answer in time. Check your internet connection and try again.")
		if "ssl" in lowered or "certificate" in lowered:
			return _(
				"A secure connection to GitHub could not be made. Check that the date and time of this computer "
				"are correct, and that no antivirus or proxy is interfering with secure connections."
			)
		if "proxy" in lowered:
			return _("The proxy server blocked or did not answer the connection to GitHub. Check your proxy settings.")
		return _("Could not reach GitHub. Check your internet connection and try again.")
	if code == 401:
		return _("GitHub rejected your token. Set a new token in NVDA Settings under GitHub for NVDA.")
	if code in (403, 429):
		retry_after = str(headers.get("Retry-After", "")).strip()
		exhausted = (
			str(headers.get("X-RateLimit-Remaining", "")) == "0"
			or code == 429
			or "rate limit" in detail.lower()
		)
		if exhausted:
			if retry_after.isdigit():
				return _("GitHub rate limit reached. Try again in {seconds} seconds.").format(seconds=retry_after)
			return _("GitHub rate limit reached. Wait a few minutes, or set a token to get a higher limit.")
		if headers.get("X-GitHub-SSO"):
			return _(
				"Your organization requires single sign-on. Open github.com/settings/tokens "
				"and authorize this token for the organization."
			)
		needs = str(headers.get("X-Accepted-OAuth-Scopes") or headers.get("X-Accepted-GitHub-Permissions") or "").strip()
		if needs:
			needs = " " + _("This action needs a token with: {permissions}.").format(permissions=truncate(needs, 120))
		return (_("Permission denied. Your token may be missing a required permission.") + needs + " " + detail).strip()
	if code == 404:
		hint = _("Not found, or your token cannot access it.")
		try:
			if not has_token():
				hint = _("Not found. If it is private, set your token in NVDA Settings under GitHub for NVDA first.")
		except Exception:
			pass
		return (hint + " " + detail).strip()
	if code == 409:
		return (
			_("Conflict. The item changed on GitHub or is in a state that does not allow this.")
			+ " " + detail
		).strip()
	if code == 410:
		return _("This feature is turned off for this repository.")
	if code == 422:
		return (_("GitHub could not accept that.") + " " + detail).strip()
	if code in (500, 502, 503, 504):
		return _("GitHub is having problems right now. Try again in a moment.")
	return _("GitHub error {code}.").format(code=code) + (" " + detail if detail else "")


def parse_label(label):
	plain = []
	mark = -1
	i = 0
	label = label or ""
	while i < len(label):
		char = label[i]
		if char == "&" and i + 1 < len(label):
			nxt = label[i + 1]
			if nxt == "&":
				plain.append("&")
				i += 2
				continue
			if mark == -1:
				mark = len(plain)
			i += 1
			continue
		plain.append(char)
		i += 1
	return "".join(plain), mark


def build_label(plain, mark=-1):
	out = []
	for index, char in enumerate(plain):
		if char == "&":
			out.append("&&")
			continue
		if index == mark:
			out.append("&")
		out.append(char)
	return "".join(out)


def escape_label(text):
	return str(text).replace("&", "&&")


def strip_mnemonic(label):
	return parse_label(label)[0]


def _pick_key(plain, used):
	candidates = []
	for index, char in enumerate(plain):
		if not char.isalnum() or not char.isascii():
			continue
		starts_word = index == 0 or not plain[index - 1].isalnum()
		candidates.append((0 if starts_word else 1, index))
	for _priority, index in sorted(candidates):
		key = plain[index].lower()
		if key not in used:
			used.add(key)
			return index
	return -1


def resolve_access_keys(labels, first=()):
	parsed = [parse_label(label) for label in labels]
	used = set()
	chosen = [None] * len(parsed)
	order = [n for n in first if 0 <= n < len(parsed)]
	order += [n for n in range(len(parsed)) if n not in order]
	for n in order:
		plain, mark = parsed[n]
		if mark >= 0:
			key = plain[mark].lower()
			if key not in used:
				used.add(key)
				chosen[n] = mark
	for n, (plain, mark) in enumerate(parsed):
		if mark >= 0 and chosen[n] is None:
			chosen[n] = _pick_key(plain, used)
	result = []
	for n, (plain, mark) in enumerate(parsed):
		if mark < 0:
			result.append(labels[n])
		else:
			result.append(build_label(plain, chosen[n]))
	return result


Decoded = namedtuple("Decoded", "text encoding crlf editable")


def decode_text(data):
	if not data:
		return Decoded("", "utf-8", False, True)
	sample = data[:8192]
	if b"\x00" in sample:
		return None
	controls = sum(1 for b in sample if b < 9 or 13 < b < 32)
	if controls / len(sample) > 0.1:
		return None
	crlf = b"\r\n" in data
	try:
		text = data.decode("utf-8")
		encoding = "utf-8-sig" if data.startswith(codecs.BOM_UTF8) else "utf-8"
		if encoding == "utf-8-sig":
			text = text[1:] if text.startswith("﻿") else text
		return Decoded(text.replace("\r\n", "\n").replace("\r", "\n"), encoding, crlf, True)
	except UnicodeDecodeError:
		pass
	try:
		text = data.decode("cp1252")
	except UnicodeDecodeError:
		return None
	return Decoded(text.replace("\r\n", "\n").replace("\r", "\n"), "cp1252", crlf, False)


def encode_text(text, encoding="utf-8", crlf=False):
	text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
	if crlf:
		text = text.replace("\n", "\r\n")
	if encoding == "utf-8-sig":
		return codecs.BOM_UTF8 + text.encode("utf-8")
	return text.encode(encoding)


def normalize_newlines(text):
	return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def split_names(text):
	seen = set()
	names = []
	for part in re.split(r"[,\n]", text or ""):
		part = part.strip()
		if part and part.lower() not in seen:
			seen.add(part.lower())
			names.append(part)
	return names


def clean_branch_name(name):
	name = re.sub(r"\s+", "-", (name or "").strip())
	name = re.sub(r"[~^:?*\[\\]+", "", name)
	name = re.sub(r"\.{2,}", ".", name)
	name = name.strip("/.")
	return name.removesuffix(".lock")


def line_count(text):
	return (text or "").count("\n") + 1 if text else 0


_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DataBlob(ctypes.Structure):
	_fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


_dlls = {}


def _windll(name):
	if name not in _dlls:
		_dlls[name] = ctypes.WinDLL(name, use_last_error=True)
	return _dlls[name]


def _dpapi(data, protect):
	crypt32 = _windll("crypt32")
	kernel32 = _windll("kernel32")
	kernel32.LocalFree.argtypes = [ctypes.c_void_p]
	kernel32.LocalFree.restype = ctypes.c_void_p
	blob_pointer = ctypes.POINTER(_DataBlob)
	if protect:
		function = crypt32.CryptProtectData
		function.argtypes = [
			blob_pointer, ctypes.c_wchar_p, blob_pointer, ctypes.c_void_p, ctypes.c_void_p,
			ctypes.c_uint32, blob_pointer,
		]
	else:
		function = crypt32.CryptUnprotectData
		function.argtypes = [
			blob_pointer, ctypes.c_void_p, blob_pointer, ctypes.c_void_p, ctypes.c_void_p,
			ctypes.c_uint32, blob_pointer,
		]
	function.restype = ctypes.c_int
	buffer = ctypes.create_string_buffer(data, len(data))
	source = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
	target = _DataBlob()
	if not function(
		ctypes.byref(source), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(target)
	):
		raise OSError(ctypes.get_last_error(), "Windows data protection call failed")
	try:
		return ctypes.string_at(target.pbData, target.cbData)
	finally:
		kernel32.LocalFree(ctypes.cast(target.pbData, ctypes.c_void_p))


def dpapi_protect(data):
	return _dpapi(data, True)


def dpapi_unprotect(data):
	return _dpapi(data, False)


class TokenStore:

	def __init__(self, directory, protect=dpapi_protect, unprotect=dpapi_unprotect):
		self.directory = directory
		self.path = os.path.join(directory, "gh_token.dat")
		self.legacy_path = os.path.join(directory, "gh_token.txt")
		self._protect = protect
		self._unprotect = unprotect
		self._cache = None
		self._lock = threading.RLock()
		self._warned = False

	def load(self):
		with self._lock:
			if self._cache is not None:
				return self._cache
			token = ""
			try:
				if os.path.exists(self.path):
					with open(self.path, "r", encoding="ascii") as f:
						raw = base64.b64decode(f.read().strip())
					token = self._unprotect(raw).decode("utf-8").strip()
				elif os.path.exists(self.legacy_path):
					with open(self.legacy_path, "r", encoding="utf-8") as f:
						token = f.read().strip()
					if token and self.save(token):
						self._remove(self.legacy_path)
			except Exception:
				if not self._warned:
					self._warned = True
					log.error("GitHub for NVDA: could not read the stored token", exc_info=True)
				return ""
			self._cache = token
			return token

	def save(self, token):
		token = str(token or "").strip()
		if not token:
			return False
		with self._lock:
			try:
				os.makedirs(self.directory, exist_ok=True)
				encrypted = self._protect(token.encode("utf-8"))
				temporary = self.path + ".tmp"
				with open(temporary, "w", encoding="ascii") as f:
					f.write(base64.b64encode(encrypted).decode("ascii"))
				os.replace(temporary, self.path)
				self._cache = token
				self._warned = False
				return True
			except Exception:
				log.error("GitHub for NVDA: could not save the token", exc_info=True)
				return False

	def delete(self):
		with self._lock:
			removed_main = self._remove(self.path)
			removed_legacy = self._remove(self.legacy_path)
			ok = removed_main and removed_legacy
			self._cache = "" if ok else None
			return ok

	@staticmethod
	def _remove(path):
		try:
			if os.path.exists(path):
				os.remove(path)
			return True
		except OSError:
			log.error("GitHub for NVDA: could not remove %s", path, exc_info=True)
			return False


SECTION = "githubForNVDA"

CONFIG_SPEC = {
	"itemsPerPage": "integer(min=10, max=100, default=30)",
	"notificationInterval": "integer(min=0, max=1440, default=0)",
	"notificationSeconds": "integer(min=0, max=86400, default=0)",
	"notificationFilter": "integer(min=0, max=1, default=0)",
	"notificationDetails": "boolean(default=False)",
	"notificationBeep": "boolean(default=True)",
	"notificationSound": "string(default='default')",
	"notificationSoundFile": "string(default='')",
	"whatsNewSeenVersion": "string(default='')",
	"markReadOnView": "boolean(default=True)",
	"wrapFileText": "boolean(default=False)",
	"askCommitMessage": "boolean(default=False)",
	"uploadProgressBeep": "boolean(default=True)",
	"downloadFolder": "string(default='')",
	"autoUpdate": "boolean(default=True)",
	"downloadSort": "string(default='most')",
	"announcementSeen": "string(default='')",
	"developerDelivery": "string(default='startup')",
	"developerAccess": "boolean(default=False)",
	"detailedLogOn": "boolean(default=True)",
	"activityKinds": "string(default='stars,unstars,downloads,issues,closed,comments,pulls,reviews,forks,watchers,followers,unfollows,releases,pushes,members,unwatches,reviewcomments,commitcomments,branches,wiki,public')",
	"activitySeconds": "integer(default=60)",
	"downloadCheckSeconds": "integer(default=0)",
}

DEFAULTS = {
	"itemsPerPage": 30,
	"notificationInterval": 0,
	"notificationSeconds": 0,
	"notificationFilter": 0,
	"notificationDetails": False,
	"notificationBeep": True,
	"notificationSound": "default",
	"notificationSoundFile": "",
	"whatsNewSeenVersion": "",
	"markReadOnView": True,
	"wrapFileText": False,
	"askCommitMessage": False,
	"uploadProgressBeep": True,
	"downloadFolder": "",
	"autoUpdate": True,
	"downloadSort": "most",
	"announcementSeen": "",
	"developerDelivery": "startup",
	"developerAccess": False,
	"detailedLogOn": True,
	"activityKinds": "stars,unstars,downloads,issues,closed,comments,pulls,reviews,forks,watchers,followers,unfollows,releases,pushes,members,unwatches,reviewcomments,commitcomments,branches,wiki,public",
	"activitySeconds": 60,
	"downloadCheckSeconds": 0,
}

NOTIFICATION_INTERVALS = (0, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)

NOTIFICATION_FILTER_ALL, NOTIFICATION_FILTER_DIRECT = 0, 1


def register_prefs():
	config.conf.spec[SECTION] = CONFIG_SPEC


def get_pref(key):
	if key == "notificationSoundFile":
		return str(_read_pref(key) or "").replace("github_for_nvda", _FOLDER)
	return _read_pref(key)


def _read_pref(key):
	default = DEFAULTS[key]
	try:
		value = config.conf[SECTION][key]
		if isinstance(default, bool):
			return value.strip().lower() in ("true", "1", "yes", "on") if isinstance(value, str) else bool(value)
		if isinstance(default, int):
			return int(value)
		return value
	except Exception:
		return default


def set_pref(key, value):
	try:
		config.conf[SECTION][key] = value
	except Exception:
		log.error("GitHub for NVDA: could not save setting %s", key, exc_info=True)


def notification_seconds():
	try:
		seconds = int(get_pref("notificationSeconds") or 0)
		if seconds > 0:
			return seconds
		return max(0, int(get_pref("notificationInterval") or 0)) * 60
	except (TypeError, ValueError):
		return 0


_bulk = threading.local()


def items_per_page():
	if getattr(_bulk, "on", False):
		return 100
	try:
		return max(10, min(100, int(get_pref("itemsPerPage"))))
	except (TypeError, ValueError):
		return DEFAULTS["itemsPerPage"]


def downloads_dir():
	configured = str(get_pref("downloadFolder") or "").strip()
	if configured:
		try:
			os.makedirs(configured, exist_ok=True)
			return configured
		except OSError:
			log.debugWarning("Configured download folder is not usable: %s", configured)
	folder = os.path.join(os.path.expanduser("~"), "Downloads")
	try:
		os.makedirs(folder, exist_ok=True)
	except OSError:
		folder = os.path.expanduser("~")
	return folder


_FOLDER = "githubForNVDA"

_store = None


def config_dir():
	path = os.path.join(globalVars.appArgs.configPath, _FOLDER)
	try:
		os.makedirs(path, exist_ok=True)
	except OSError:
		log.error("GitHub for NVDA: cannot create %s", path, exc_info=True)
	return path


def _token_store():
	global _store
	if _store is None:
		_store = TokenStore(config_dir())
	return _store


def load_token():
	return _token_store().load()


def save_token(token):
	return _token_store().save(token)


def delete_token():
	return _token_store().delete()


def has_token():
	return bool(load_token())


API_ROOT = "https://api.github.com"
UPLOADS_ROOT = "https://uploads.github.com"
USER_AGENT = "GitHubForNVDA"
API_VERSION = "2022-11-28"
_RETRY_STATUS = frozenset({502, 503, 504})

rate_limits = {}


class Result(namedtuple("Result", "code data headers")):

	__slots__ = ()

	@property
	def ok(self):
		return 200 <= self.code < 300

	@property
	def message(self):
		return error_text(self.code, self.data, self.headers)

	@property
	def has_next(self):
		return has_next_page(self.headers)


_session = None
_session_lock = threading.Lock()


def get_session():
	global _session
	with _session_lock:
		if _session is None:
			session = requests.Session()
			adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=10)
			session.mount("https://", adapter)
			_session = session
		return _session


def close_session():
	global _session
	with _session_lock:
		if _session is not None:
			try:
				_session.close()
			except Exception:
				log.debugWarning("Closing the GitHub session failed", exc_info=True)
			_session = None


def auth_headers(token=None, accept=None):
	headers = {
		"User-Agent": USER_AGENT,
		"Accept": accept or "application/vnd.github+json",
		"X-GitHub-Api-Version": API_VERSION,
	}
	token = load_token() if token is None else token
	token = (token or "").strip()
	if token:
		headers["Authorization"] = f"Bearer {token}"
	return headers


def _remember_rate_limit(headers):
	try:
		resource = headers.get("X-RateLimit-Resource")
		if resource and headers.get("X-RateLimit-Limit"):
			rate_limits[resource] = {
				"limit": int(headers.get("X-RateLimit-Limit")),
				"remaining": int(headers.get("X-RateLimit-Remaining", 0)),
				"reset": int(headers.get("X-RateLimit-Reset", 0)),
			}
	except (TypeError, ValueError):
		pass


CONNECT_TIMEOUT = 8


class ProgressBody:

	def __init__(self, stream, on_sent):
		self.stream = stream
		self.on_sent = on_sent
		self.size = stream.seek(0, os.SEEK_END)
		self.rewind()

	def __len__(self):
		return self.size

	def __iter__(self):
		return iter(lambda: self.read(8192), b"")

	def rewind(self):
		self.stream.seek(0)
		self.sent = 0

	def read(self, size=-1):
		chunk = self.stream.read(size)
		self.sent += len(chunk)
		if chunk:
			self.on_sent(self.sent / self.size)
		return chunk


def trace(message):
	try:
		if get_pref("detailedLogOn"):
			log.info("GitHub for NVDA: " + message)
	except Exception:
		log.debugWarning("GitHub for NVDA: could not write to the log", exc_info=True)


_etags = {}


def say_after_close(message):
	wx.CallAfter(wx.CallLater, 700, say, message)


def cached_get(url, params=None, **kwargs):
	key = (url, str(params), str(kwargs.get("accept")), get_pref("developerAccess"))
	old = _etags.get(key)
	res = gh("GET", url, params=params, headers={"If-None-Match": old[0]} if old else None, **kwargs)
	if res.code == 304 and old:
		return Result(200, old[1], res.headers)
	etag = (res.headers or {}).get("ETag")
	if res.ok and etag:
		_etags[key] = (etag, res.data)
	return res


def gh(method, url, *args, **kwargs):
	started = time.time()
	res = _gh(method, url, *args, **kwargs)
	if res.code != 304:
		story, problem = request_story(method, url.split("?")[0].replace(API_ROOT, ""), res.code)
		diary(story + ("\n      Where: " + where_in_code() if problem else ""), problem)
	if res.code != 304:
		trace("%s %s gave %s in %.1f s%s" % (
			method, url.split("?")[0], res.code, time.time() - started,
			"" if res.ok else ": " + str(res.message)[:300],
		))
	return res


def _gh(
	method, url, params=None, body=None, accept=None, auth=True, timeout=30,
	stream=False, binary=False, data=None, headers=None, retries=None, on_sent=None,
):
	method = method.upper()
	if not url.startswith("http"):
		url = API_ROOT + url
	send_token = auth and url.startswith((API_ROOT + "/", UPLOADS_ROOT + "/"))
	request_headers = auth_headers(None if send_token else "", accept)
	if method in ("GET", "HEAD"):
		request_headers["Cache-Control"] = "no-cache"
		request_headers["Pragma"] = "no-cache"
	if headers:
		request_headers.update(headers)
	if on_sent:
		if data is None:
			data = io.BytesIO(json.dumps(body).encode("utf-8"))
			request_headers["Content-Type"] = "application/json"
		data = ProgressBody(data, on_sent)
		if not data.size:
			data = b""
	attempts = (2 if method in ("GET", "HEAD") else 0) if retries is None else retries
	response = None
	slow = 0
	wait = (min(CONNECT_TIMEOUT, timeout), timeout) if isinstance(timeout, (int, float)) else timeout
	for attempt in range(attempts + 1):
		if isinstance(data, ProgressBody):
			data.rewind()
		try:
			response = get_session().request(
				method, url, headers=request_headers, params=params,
				json=body if data is None else None, data=data, timeout=wait, stream=stream,
			)
		except requests.exceptions.Timeout:
			slow += 1
			if attempt < attempts and slow < 2:
				time.sleep(0.6 * (attempt + 1))
				continue
			return Result(0, "Timed out", {})
		except requests.exceptions.RequestException as e:
			if attempt < attempts:
				time.sleep(0.6 * (attempt + 1))
				continue
			return Result(0, str(e), {})
		except Exception as e:
			log.error("GitHub for NVDA: the request could not be sent", exc_info=True)
			return Result(-9, f"{type(e).__name__}: {e}", {})
		if response.status_code in _RETRY_STATUS and attempt < attempts:
			response.close()
			time.sleep(0.6 * (attempt + 1))
			continue
		break
	if response is None:
		return Result(0, "No response", {})
	_remember_rate_limit(response.headers)
	if stream and response.status_code < 400:
		return Result(response.status_code, response, response.headers)
	if binary and response.status_code < 400:
		return Result(response.status_code, response.content, response.headers)
	try:
		payload = response.json() if response.content else None
	except ValueError:
		payload = response.text
	return Result(response.status_code, payload, response.headers)


def gh_paged(url, params=None, max_items=1000, per_page=100, unwrap=None):
	params = dict(params or {})
	params.setdefault("per_page", per_page)
	items = []
	next_url = url
	first = True
	last = None
	truncated = False

	def add(res):
		if isinstance(res.data, dict):
			items.extend(res.data.get(unwrap or "items", []))
		elif isinstance(res.data, list):
			items.extend(res.data)

	while next_url:
		res = gh("GET", next_url, params=params if first else None)
		if not res.ok:
			return res
		add(res)
		last = res
		link = (res.headers or {}).get("Link", "")
		next_url = parse_link_header(link).get("next")
		if first and next_url:
			total = last_page(res.headers)
			size = int(params.get("per_page") or per_page)
			wanted = min(total or 0, -(-max_items // size))
			if wanted > 2:
				rest = run_parallel([
					(lambda n=n: gh("GET", url, params=dict(params, page=n))) for n in range(2, wanted + 1)
				], limit=3)
				for result in rest:
					if not isinstance(result, Result) or not result.ok:
						return result if isinstance(result, Result) else Result(-9, str(result), {})
					add(result)
					last = result
				if total and total > wanted:
					truncated = True
				next_url = None
				break
		first = False
		if next_url and len(items) >= max_items:
			truncated = True
			break
	headers = dict(last.headers) if last else {}
	if truncated:
		headers["X-Truncated"] = "1"
	return Result(200, items[:max_items], headers)


class FilteredPager:

	def __init__(self, url, keep, base_params=None):
		self.url = url
		self.keep = keep
		self.base_params = dict(base_params or {})
		self._starts = {}

	def fetch(self, page, per_page, key=(), params=None):
		api_page = self._starts.get((key, page), page)
		visible = []
		last = None
		more = False
		while True:
			query = dict(self.base_params)
			query.update(params or {})
			query.update(per_page=per_page, page=api_page)
			res = gh("GET", self.url, params=query)
			if not res.ok or not isinstance(res.data, list):
				return res
			last = res
			visible = [item for item in res.data if self.keep(item)]
			more = res.has_next
			if visible or not more:
				break
			api_page += 1
		if more:
			self._starts[(key, page + 1)] = api_page + 1
		return Result(last.code, visible, last.headers)


_identity = {"login": "", "problem": ""}


def current_login():
	if _identity["login"]:
		return _identity["login"]
	res = gh("GET", "/user")
	if res.ok and isinstance(res.data, dict):
		_identity["login"] = res.data.get("login", "") or ""
		_identity["problem"] = ""
	else:
		_identity["problem"] = res.message if has_token() else _("No token is set. Set your GitHub token in NVDA Settings under GitHub for NVDA.")
	return _identity["login"]


def login_problem():
	return _identity.get("problem", "")


def forget_identity():
	_identity["login"] = ""
	_identity["problem"] = ""


_executor = None
_executor_lock = threading.Lock()


def _pool():
	global _executor
	with _executor_lock:
		if _executor is None:
			_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="githubForNVDA")
		return _executor


def shutdown():
	global _executor
	with _executor_lock:
		pool, _executor = _executor, None
	if pool is not None:
		pool.shutdown(wait=False, cancel_futures=True)


def say(message):
	trace("said: " + str(message)[:200])
	try:
		queueHandler.queueFunction(queueHandler.eventQueue, ui.message, message)
	except Exception:
		log.debugWarning("GitHub for NVDA: say() failed", exc_info=True)


def report_problem(error):
	if isinstance(error, RuntimeError) and "deleted" in str(error).lower():
		return
	log.error("GitHub for NVDA: an action failed", exc_info=(type(error), error, error.__traceback__))
	say(Result(-9, f"{type(error).__name__}: {error}", {}).message)


def safe(handler):

	def wrapper(*args, **kwargs):
		try:
			return handler(*args, **kwargs)
		except Exception as e:
			diary("An action stopped because of a fault in the add-on (%s: %s). Send this file to the developer.%s"
				% (type(e).__name__, e, trace_lines(e)), True)
			report_problem(e)

	return wrapper


def _deliver(callback, *args):
	try:
		callback(*args)
	except Exception as e:
		report_problem(e)


def run_parallel(jobs, limit=5):
	jobs = list(jobs)
	results = [None] * len(jobs)
	if not jobs:
		return results

	def call(index):
		_bulk.on = True
		try:
			results[index] = jobs[index]()
		except Exception as e:
			log.error("GitHub for NVDA: a parallel request failed", exc_info=True)
			results[index] = Result(-9, f"{type(e).__name__}: {e}", {})

	if len(jobs) == 1:
		call(0)
		return results
	with ThreadPoolExecutor(max_workers=min(limit, len(jobs)), thread_name_prefix="githubForNVDAparallel") as pool:
		list(pool.map(call, range(len(jobs))))
	return results


def run_async(func, callback=None):

	def worker():
		try:
			result = func()
		except Exception as e:
			log.error("GitHub for NVDA: background task failed", exc_info=True)
			result = Result(-9, f"{type(e).__name__}: {e}", {})
		if callback:
			wx.CallAfter(_deliver, callback, result)

	try:
		_pool().submit(worker)
	except RuntimeError:
		log.debugWarning("GitHub for NVDA: worker pool is shut down")


def ask_yes_no(parent, message, title=None):
	finished = threading.Event()
	answer = [False]

	def show():
		try:
			answer[0] = confirm(parent, message, title, yes=_("Overwrite"))
		except Exception:
			log.debugWarning("GitHub for NVDA: question could not be shown", exc_info=True)
		finally:
			finished.set()

	wx.CallAfter(show)
	while not finished.wait(0.5):
		if _executor is None:
			return False
	return answer[0]


def open_url(url):
	if url and str(url).lower().startswith(("https://", "http://")):
		try:
			opened = webbrowser.open(url)
		except Exception as e:
			log.error("GitHub for NVDA: could not open the browser", exc_info=True)
			say(_("Could not open your browser: {error}").format(error=e))
			return
		if opened is False:
			say(_("Could not open your browser. Copy the link and open it yourself."))
			return
		say(_("Opening in your browser"))
	else:
		say(_("There is no web address to open."))


PAD = 5


_open_modals = 0


def open_window_count():
	return _open_modals


def show_modal(dialog):
	global _open_modals
	_open_modals += 1
	top_level = dialog.GetParent() is gui.mainFrame
	if top_level:
		gui.mainFrame.prePopup()
	try:
		return dialog.ShowModal()
	finally:
		_open_modals -= 1
		if top_level:
			gui.mainFrame.postPopup()
		dialog.Destroy()


def copy_to_clipboard(text, message=None):
	try:
		if api.copyToClip(str(text)) is False:
			ui.message(_("Could not copy to the clipboard."))
		else:
			ui.message(message or _("Copied to the clipboard."))
	except Exception as e:
		ui.message(_("Failed to copy: {error}").format(error=e))


def get_clipboard_text():
	try:
		text = api.getClipData()
		if isinstance(text, str):
			return text
	except Exception:
		log.debugWarning("GitHub for NVDA: NVDA clipboard read failed", exc_info=True)
	text = ""
	try:
		if wx.TheClipboard.Open():
			try:
				data = wx.TextDataObject()
				if wx.TheClipboard.GetData(data):
					text = data.GetText()
			finally:
				wx.TheClipboard.Close()
	except Exception:
		log.debugWarning("GitHub for NVDA: clipboard read failed", exc_info=True)
	return text


def confirm(parent, message, title=None, warning=False, default_no=False, yes=None, no=None):
	style = wx.OK | wx.CANCEL | (wx.ICON_WARNING if warning else wx.ICON_QUESTION)
	if default_no:
		style |= wx.CANCEL_DEFAULT
	dialog = wx.MessageDialog(parent, message, title or _("Confirm"), style)
	dialog.SetOKCancelLabels(yes or title or _("Continue"), no or _("Cancel"))
	try:
		return dialog.ShowModal() == wx.ID_OK
	finally:
		dialog.Destroy()


def inform(parent, message, title=None):
	wx.MessageBox(message, title or _("GitHub for NVDA"), wx.OK | wx.ICON_INFORMATION, parent)


def ask_choice(parent, title, message, options, selection=0):
	dlg = wx.SingleChoiceDialog(parent, message, title, list(options))
	try:
		if 0 <= selection < len(options):
			dlg.SetSelection(selection)
		if dlg.ShowModal() == wx.ID_OK:
			return dlg.GetSelection()
	finally:
		dlg.Destroy()
	return None


def ask_multi_choice(parent, title, message, options, selected=()):
	dlg = wx.MultiChoiceDialog(parent, message, title, list(options))
	try:
		dlg.SetSelections([i for i in selected if 0 <= i < len(options)])
		if dlg.ShowModal() == wx.ID_OK:
			return list(dlg.GetSelections())
	finally:
		dlg.Destroy()
	return None


def _walk(window):
	for child in window.GetChildren():
		yield child
		yield from _walk(child)


def apply_access_keys(window):
	kinds = (wx.Button, wx.StaticText, wx.CheckBox, wx.RadioButton)
	widgets = [w for w in _walk(window) if isinstance(w, kinds) and w.IsShown()]
	labels = [w.GetLabel() for w in widgets]
	back = strip_mnemonic(_("&Back")).strip()
	first = [
		n for n, w in enumerate(widgets)
		if isinstance(w, wx.Button) and strip_mnemonic(labels[n]).strip() == back
	]
	for widget, old, new in zip(widgets, labels, resolve_access_keys(labels, first)):
		if old != new:
			widget.SetLabel(new)


def make_label(parent, text, wrap=0):
	label = wx.StaticText(parent, label=text)
	if wrap and len(strip_mnemonic(text)) > 70:
		label.Wrap(wrap)
	return label


TEXT_WIDTH = 900


class AccessibleDialog(wx.Dialog):

	def __init__(self, parent, title, size=wx.DefaultSize, resizable=True):
		style = wx.DEFAULT_DIALOG_STYLE | (wx.RESIZE_BORDER if resizable else 0)
		super().__init__(parent, title=title, size=size, style=style)
		self._dead = False
		self._close_approved = False
		diary("Opened the window: %s" % title)
		trace("window opened: %s (%s)" % (title, type(self).__name__))
		self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
		self.Bind(wx.EVT_CLOSE, self._on_close_window)
		self.Bind(wx.EVT_BUTTON, self._on_cancel_button, id=wx.ID_CANCEL)
		self.Bind(wx.EVT_CHAR_HOOK, self._on_list_char_hook)

	def _on_list_char_hook(self, event):
		code = event.GetKeyCode()
		focus = wx.Window.FindFocus()
		if (
			isinstance(focus, wx.ListBox) and not event.HasModifiers()
			and (self.IsDescendant(focus) if hasattr(self, "IsDescendant") else True)
		):
			if code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
				action = getattr(focus, "enter_action", None)
			elif code in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE):
				action = getattr(focus, "delete_action", None)
			else:
				action = None
			if action:
				safe(action)()
				return
		event.Skip()

	def _on_destroy(self, event):
		if event.GetEventObject() is self:
			self._dead = True
			trace("window closed: %s" % type(self).__name__)
		event.Skip()

	@property
	def alive(self):
		return not self._dead

	def can_close(self):
		return True

	def _may_close(self):
		if self._close_approved:
			return True
		self._close_approved = bool(self.can_close())
		return self._close_approved

	def request_close(self):
		if self._may_close():
			self.EndModal(wx.ID_CANCEL)
		else:
			self._close_approved = False

	def _on_close_window(self, event):
		if event.CanVeto() and not self._may_close():
			self._close_approved = False
			event.Veto()
			return
		event.Skip()

	def _on_cancel_button(self, event):
		self.request_close()

	def run(self, work, done=None):

		def guarded(result):
			if not self._dead:
				done(result)

		run_async(work, guarded if done else None)

	def layout(self, sizer, fit=False, focus=None):
		if fit:
			self.SetSizerAndFit(sizer)
		else:
			self.SetSizer(sizer)
		apply_access_keys(self)
		self._widen_text_boxes(sizer)
		self.Centre()
		if focus is not None:
			focus.SetFocus()

	def _widen_text_boxes(self, sizer):
		width = min(TEXT_WIDTH, wx.GetDisplaySize()[0] - 80)
		boxes, waiting = [], list(self.GetChildren())
		while waiting:
			child = waiting.pop()
			if isinstance(child, wx.TextCtrl):
				boxes.append(child)
		for box in boxes:
			box.SetMinSize((width, box.GetMinSize().height))
		if boxes:
			needed = sizer.ComputeFittingWindowSize(self)
			current = self.GetSize()
			self.SetSize((max(current.width, needed.width), max(current.height, needed.height)))
			self.Layout()

	def close_button(self, label=None):
		return wx.Button(self, wx.ID_CANCEL, label or _("&Back"))

	def add_button(self, row, label, handler, flags=wx.ALL, border=3):
		action = handler

		def handler(event):
			diary("Pressed the button: %s" % button.GetLabel().replace("&", ""))
			trace("button pressed: %s in %s" % (button.GetLabel().replace("&", ""), type(self).__name__))
			return action(event)

		button = wx.Button(self, label=label)
		button.Bind(wx.EVT_BUTTON, safe(handler))
		row.Add(button, 0, flags, border)
		return button

	def popup_menu(self, entries, position=None):
		menu = self._build_menu(entries)
		try:
			if position is None:
				self.PopupMenu(menu)
			else:
				self.PopupMenu(menu, position)
		finally:
			menu.Destroy()

	def menu_position(self, event, widget):
		position = event.GetPosition()
		if position == wx.DefaultPosition:
			position = widget.ClientToScreen(wx.Point(20, 20))
		return self.ScreenToClient(position)

	def _build_menu(self, entries):
		menu = wx.Menu()
		real = [e for e in entries if e is not None]
		labels = iter(resolve_access_keys([e[0] for e in real]))
		for entry in entries:
			if entry is None:
				menu.AppendSeparator()
				continue
			label = next(labels)
			if isinstance(entry[1], (list, tuple)):
				menu.AppendSubMenu(self._build_menu(entry[1]), label)
				continue
			item = menu.Append(wx.ID_ANY, label)
			menu.Bind(wx.EVT_MENU, lambda e, h=safe(entry[1]): wx.CallAfter(h), item)
		return menu


class TextViewDialog(AccessibleDialog):

	def __init__(self, parent, title, text="", buttons=None, label=None, wrap=True, size=(740, 560)):
		super().__init__(parent, title, size)
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=label or _("&Content:")), 0, wx.ALL, PAD)
		style = wx.TE_MULTILINE | wx.TE_READONLY | (wx.TE_BESTWRAP if wrap else wx.TE_DONTWRAP | wx.HSCROLL)
		self.text = wx.TextCtrl(self, value=text, style=style)
		sizer.Add(self.text, 1, wx.EXPAND | wx.ALL, PAD)
		row = wx.WrapSizer(wx.HORIZONTAL)
		self.buttons = []
		for button_label, handler in buttons or []:
			button = wx.Button(self, label=button_label)
			button.Bind(wx.EVT_BUTTON, lambda e, h=handler: h(self))
			row.Add(button, 0, wx.ALL, 3)
			self.buttons.append(button)
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		self.layout(sizer, focus=self.text)
		self.text.SetInsertionPoint(0)

	def set_text(self, text):
		self.text.SetValue(text)
		self.text.SetInsertionPoint(0)


class FormDialog(AccessibleDialog):

	def __init__(self, parent, title, fields, checks=(), choices=(), ok_label=None, intro="", extra=None, radios=()):
		super().__init__(parent, title, (580, -1))
		self.values = {}
		self._controls = {}
		self._required = {}
		sizer = wx.BoxSizer(wx.VERTICAL)
		if intro:
			sizer.Add(make_label(self, intro, wrap=540), 0, wx.ALL, PAD)
		for field in fields:
			label, key = field[0], field[1]
			multiline = field[2] if len(field) > 2 else False
			default = field[3] if len(field) > 3 else ""
			required = field[4] if len(field) > 4 else False
			sizer.Add(make_label(self, label, wrap=540), 0, wx.LEFT | wx.TOP, PAD)
			control = wx.TextCtrl(
				self, value=default or "", style=(wx.TE_MULTILINE | wx.TE_BESTWRAP) if multiline else 0,
				size=(540 if multiline else -1, 200 if multiline else -1),
			)
			sizer.Add(control, 1 if multiline else 0, wx.EXPAND | wx.ALL, PAD)
			self._controls[key] = control
			self._required[key] = (required, label)
		for choice in choices:
			label, key, options = choice[0], choice[1], choice[2]
			selected = choice[3] if len(choice) > 3 else 0
			sizer.Add(make_label(self, label), 0, wx.LEFT | wx.TOP, PAD)
			control = wx.Choice(self, choices=list(options))
			control.SetSelection(selected if 0 <= selected < len(options) else 0)
			sizer.Add(control, 0, wx.ALL, PAD)
			self._controls[key] = control
		for radio in radios:
			label, key, options = radio[0], radio[1], radio[2]
			selected = radio[3] if len(radio) > 3 else 0
			control = wx.RadioBox(self, label=label, choices=list(options), majorDimension=1, style=wx.RA_SPECIFY_COLS)
			control.SetSelection(selected if 0 <= selected < len(options) else 0)
			sizer.Add(control, 0, wx.ALL, PAD)
			self._controls[key] = control
		for label, key, default in checks:
			control = wx.CheckBox(self, label=label)
			control.SetValue(bool(default))
			sizer.Add(control, 0, wx.ALL, PAD)
			self._controls[key] = control
		self.files = []
		if extra is not None:
			extra(self, sizer)
		row = wx.BoxSizer(wx.HORIZONTAL)
		ok = wx.Button(self, wx.ID_OK, ok_label or _("&OK"))
		ok.SetDefault()
		ok.Bind(wx.EVT_BUTTON, self._on_ok)
		row.Add(ok, 0, wx.ALL, PAD)
		row.Add(wx.Button(self, wx.ID_CANCEL, _("&Cancel")), 0, wx.ALL, PAD)
		sizer.Add(row, 0, wx.ALIGN_RIGHT)
		self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
		first = fields[0][1] if fields else None
		self.layout(sizer, fit=True, focus=self._controls[first] if first else None)
		self.SetMinSize((580, -1))
		if self.GetSize().GetWidth() < 580:
			self.SetSize((580, self.GetSize().GetHeight()))
			self.Centre()

	def _on_char_hook(self, event):
		if event.ControlDown() and event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			self._on_ok(None)
		else:
			event.Skip()

	def _on_ok(self, event):
		values = {}
		for key, control in self._controls.items():
			if isinstance(control, (wx.Choice, wx.RadioBox)):
				values[key] = control.GetSelection()
			else:
				values[key] = control.GetValue()
		for key, (required, label) in self._required.items():
			if required and not str(values.get(key, "")).strip():
				name = strip_mnemonic(label).strip().rstrip(":").strip()
				ui.message(_("{field} is required.").format(field=name))
				self._controls[key].SetFocus()
				return
		values["files"] = list(self.files)
		self.values = values
		self.EndModal(wx.ID_OK)


own_progress_bars = set()


class ProgressVoice:

	STEP = 0.1

	def __init__(self, on_percent=None, on_end=None):
		self.on_percent, self.on_end = on_percent, on_end
		self.target = self.shown = 0
		self.closing = threading.Event()
		self.stopped = threading.Event()
		self.thread = threading.Thread(target=self._run, name="githubForNVDAprogress", daemon=True)
		self.thread.start()

	def set(self, percent):
		self.target = max(self.target, min(100, int(percent)))

	def finish(self, succeeded=True):
		if succeeded:
			self.target = 100
			self.closing.set()
		else:
			self.stopped.set()

	def wait(self):
		self.thread.join(15)

	def _run(self):
		log.info("GitHub for NVDA: progress sounds started, beep setting %s" % bool(get_pref("uploadProgressBeep")))
		while not self.stopped.wait(self.STEP):
			if self.shown >= self.target:
				if self.closing.is_set():
					break
				continue
			self.shown += 1
			try:
				if get_pref("uploadProgressBeep"):
					tones.beep(220 + self.shown * 10, 50)
				if self.shown % 10 == 0:
					say(_("{percent} percent").format(percent=self.shown))
				if self.on_percent:
					self.on_percent(self.shown)
			except Exception:
				log.debugWarning("GitHub for NVDA: progress report failed", exc_info=True)
		log.info("GitHub for NVDA: progress sounds ended at %d percent" % self.shown)
		if self.on_end:
			self.on_end()


class ProgressDialog(AccessibleDialog):

	def __init__(self, parent, title, first_text, cancel_label=None):
		super().__init__(parent, title, resizable=False)
		self.cancel_event = threading.Event()
		self._finished = self._closed = False
		self._last_text = ""
		sizer = wx.BoxSizer(wx.VERTICAL)
		self.label = wx.StaticText(self, label=first_text)
		sizer.Add(self.label, 0, wx.ALL, PAD)
		self.gauge = wx.Gauge(self, range=100, size=(420, -1))
		self.gauge.SetName(_("Progress"))
		sizer.Add(self.gauge, 0, wx.EXPAND | wx.ALL, PAD)
		self.cancel_button = wx.Button(self, wx.ID_CANCEL, cancel_label or _("&Cancel Upload"))
		sizer.Add(self.cancel_button, 0, wx.ALIGN_CENTER | wx.ALL, PAD)
		self.layout(sizer, fit=True, focus=self.gauge)
		self._handle = self.gauge.GetHandle()
		own_progress_bars.add(self._handle)
		self.voice = ProgressVoice(
			on_percent=lambda percent: wx.CallAfter(self._set_gauge, percent),
			on_end=lambda: wx.CallAfter(self._close),
		)

	def post(self, percent, text):
		if not self._finished:
			self.voice.set(percent)
		wx.CallAfter(self._update, text)

	def _update(self, text):
		if self._dead or self._finished:
			return
		if text and text != self._last_text:
			self._last_text = text
			self.label.SetLabel(escape_label(text))
			self.Layout()

	def _set_gauge(self, percent):
		if not self._dead and not self._closed:
			self.gauge.SetValue(percent)

	def _close(self):
		if self._dead or self._closed:
			return
		self._closed = True
		own_progress_bars.discard(self._handle)
		self.EndModal(wx.ID_OK)

	def can_close(self):
		if self._finished:
			return True
		if not self.cancel_event.is_set():
			self.cancel_event.set()
			self.label.SetLabel(_("Cancelling. Please wait..."))
			self.Layout()
			say(_("Cancelling. Please wait..."))
		return False

	def finish(self, succeeded=True):
		if self._dead:
			return
		self._finished = True
		succeeded = succeeded and not self.cancel_event.is_set()
		self.voice.finish(succeeded)
		if not succeeded:
			self._close()


def run_with_progress(parent, title, first_text, work, done, cancel_label=None):
	dialog = ProgressDialog(parent, title, first_text, cancel_label)
	box = {}

	def finished(res):
		box["result"] = res
		dialog.finish(getattr(res, "ok", True))

	run_async(lambda: work(dialog.post, dialog.cancel_event), finished)
	show_modal(dialog)
	res = box.get("result")
	if res is None:
		res = Result(-2, _("The upload was interrupted."), {})
	if getattr(parent, "alive", True):
		done(res)


def ask_form(parent, title, fields, **kwargs):
	dlg = FormDialog(parent, title, fields, **kwargs)
	try:
		if dlg.ShowModal() == wx.ID_OK:
			return dlg.values
	finally:
		dlg.Destroy()
	return None


def prompt_text(parent, title, label, value="", multiline=False):
	values = ask_form(parent, title, [(label, "value", multiline, value)])
	return None if values is None else values["value"]


def ask_commit_message(parent, default):
	if not get_pref("askCommitMessage"):
		return default
	return prompt_text(parent, _("Commit Message"), _("&Commit message:"), default)


def confirm_typed(parent, title, message, word=None):
	text = message.rstrip() + " " + _("Do you want to continue?")
	return confirm(parent, text, title, warning=True, default_no=True)


ALL_ITEMS_LIMIT = 2000


def fetch_every_page(fetch, selections, limit=ALL_ITEMS_LIMIT):
	items, page, truncated, problem = [], 1, False, ""
	_bulk.on = True
	try:
		while True:
			res = fetch(page, selections)
			if not isinstance(res, Result) or not res.ok:
				if items:
					truncated = True
					problem = res.message if isinstance(res, Result) else ""
					break
				return res
			data = res.data if isinstance(res.data, list) else []
			items.extend(data)
			if not data or not res.has_next:
				break
			if len(items) >= limit or page >= 200:
				truncated = True
				break
			if page == 1 and not getattr(fetch, "sequential", False):
				total = last_page(res.headers)
				wanted = min(total or 0, 200, -(-limit // max(1, len(data))))
				if wanted > 2:
					numbers = list(range(2, wanted + 1))
					rest = run_parallel([(lambda n=n: fetch(n, selections)) for n in numbers], limit=3)
					for number, result in zip(numbers, rest):
						if not isinstance(result, Result) or not result.ok:
							time.sleep(1.0)
							result = fetch(number, selections)
						if not isinstance(result, Result) or not result.ok:
							truncated = True
							problem = result.message if isinstance(result, Result) else ""
							break
						items.extend(result.data if isinstance(result.data, list) else [])
					if total and total > wanted:
						truncated = True
					break
			page += 1
	finally:
		_bulk.on = False
	extra = {"X-Truncated": "1"} if truncated else {}
	if problem:
		extra["X-Problem"] = problem
	return Result(200, items[:limit], extra)


class PagedListDialog(AccessibleDialog):

	def __init__(self, parent, title, fetch, label, actions, empty=None, choices=None, info="",
				size=(780, 600), on_select=None, refresh=True, filter_box=True, menu_extra=None):
		super().__init__(parent, title, size)
		self.fetch, self.label_fn, self.actions = fetch, label, actions
		self.on_select = on_select
		self.refresh_button = refresh
		self.menu_extra = list(menu_extra or [])
		self._action_buttons = {}
		self._selected_key = None
		self.empty = empty or _("No items found.")
		self.items, self.shown = [], []
		self._loaded = False
		self._labels, self._shown_labels = [], []
		self._request = 0
		self._keep = None
		self._filter_timer = None
		self._choice_controls = []

		sizer = wx.BoxSizer(wx.VERTICAL)
		if info:
			sizer.Add(make_label(self, info, wrap=700), 0, wx.ALL, PAD)
		for choice_label, options in choices or []:
			row = wx.BoxSizer(wx.HORIZONTAL)
			row.Add(make_label(self, choice_label), 0, wx.ALIGN_CENTER_VERTICAL | wx.ALL, PAD)
			control = wx.Choice(self, choices=list(options))
			control.SetSelection(0)
			control.Bind(wx.EVT_CHOICE, lambda e: self.load())
			row.Add(control, 0, wx.ALL, PAD)
			sizer.Add(row, 0)
			self._choice_controls.append(control)
		filter_row = wx.BoxSizer(wx.HORIZONTAL)
		filter_label = wx.StaticText(self, label=_("Fil&ter the list:"))
		filter_row.Add(filter_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.ALL, PAD)
		self.filter = wx.TextCtrl(self)
		self.filter.Bind(wx.EVT_TEXT, self._on_filter_text)
		filter_row.Add(self.filter, 1, wx.ALL, PAD)
		if filter_box:
			sizer.Add(filter_row, 0, wx.EXPAND)
		else:
			filter_label.Hide()
			self.filter.Hide()
		sizer.Add(wx.StaticText(self, label=_("&Items:")), 0, wx.LEFT, PAD)
		self.listbox = wx.ListBox(self)
		self.listbox.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.run_default())
		self.listbox.Bind(wx.EVT_LISTBOX, self._on_selection_changed)
		self.listbox.enter_action = self.run_default
		self.listbox.Bind(wx.EVT_KEY_DOWN, self._on_key)
		self.listbox.Bind(wx.EVT_CONTEXT_MENU, self._on_context_menu)
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, PAD)

		row = wx.WrapSizer(wx.HORIZONTAL)
		for action in actions:
			if strip_mnemonic(self._action_text(action)).strip() == _("Open"):
				continue
			button = self.add_button(row, self._action_text(action), lambda e, a=action: self.run_action(a))
			if callable(action[0]):
				self._action_buttons[id(action)] = (action, button)
		if refresh:
			self.add_button(row, _("&Refresh"), lambda e: self.load())
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		self.layout(sizer)
		self.load()

	def selections(self):
		return [c.GetSelection() for c in self._choice_controls]

	def selected(self):
		i = self.listbox.GetSelection()
		return self.shown[i] if 0 <= i < len(self.shown) else None

	def _on_key(self, event):
		code = event.GetKeyCode()
		if code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			self.run_default()
		elif code == wx.WXK_F5 and self.refresh_button:
			self.load()
		elif code == ord("F") and event.ControlDown() and self.filter.IsShown():
			self.filter.SetFocus()
		else:
			event.Skip()

	def _action_text(self, action, item=None):
		return action[0](item) if callable(action[0]) else action[0]

	def refresh_actions(self):
		item = self.selected()
		changed = False
		for action, button in self._action_buttons.values():
			text = self._action_text(action, item)
			if button.GetLabel() != text:
				button.SetLabel(text)
				changed = True
		if changed:
			apply_access_keys(self)
			self.Layout()

	def _on_selection_changed(self, event):
		event.Skip()
		self._after_selection()

	def _after_selection(self):
		item = self.selected()
		key = self.listbox.GetSelection() if item is not None else None
		self.refresh_actions()
		if self.on_select is not None and item is not None and (key, id(item)) != self._selected_key:
			self._selected_key = (key, id(item))
			try:
				self.on_select(self, item)
			except Exception:
				log.error("GitHub for NVDA: selection handler failed", exc_info=True)

	def _on_context_menu(self, event):
		entries = [(self._action_text(a, self.selected()), lambda a=a: self.run_action(a)) for a in self.actions]
		entries += [(label, lambda fn=fn: fn(self)) for label, fn in self.menu_extra]
		if entries:
			self.popup_menu(entries)

	def run_default(self):
		if self.actions:
			self.run_action(self.actions[0])

	def run_action(self, action):
		needs_item = action[2] if len(action) > 2 else True
		item = self.selected()
		if needs_item and item is None:
			ui.message(_("Select an item first."))
			return
		action[1](self, item)

	def _on_filter_text(self, event):
		self.apply_filter()
		if self._filter_timer is not None:
			self._filter_timer.Stop()
		self._filter_timer = wx.CallLater(700, self._announce_filter)

	def _announce_filter(self):
		if not self._dead:
			ui.message(_("{count} matching items").format(count=len(self.shown)))

	def _empty_text(self):
		return self.empty(self) if callable(self.empty) else self.empty

	def apply_filter(self):
		words = self.filter.GetValue().lower().split()
		pairs = [
			(item, label) for item, label in zip(self.items, self._labels)
			if all(word in label.lower() for word in words)
		]
		self.shown = [p[0] for p in pairs]
		self._shown_labels = [p[1] for p in pairs]
		rows = self._shown_labels
		if not rows and self._loaded:
			rows = [self._empty_text() if not self.items else _("No matching items.")]
		self.listbox.Set(rows)
		if rows and not self.shown:
			self.listbox.SetSelection(0)
		index = 0
		if self._keep in self._shown_labels:
			index = self._shown_labels.index(self._keep)
		self._keep = None
		self._selected_key = None
		if self.shown:
			self.listbox.SetSelection(index)
		self._after_selection()

	def load(self, page=None, keep_focus=False):
		self._request += 1
		request = self._request
		item = self.selected()
		self._keep = self.label_fn(item) if item is not None else None
		ui.message(_("Loading..."))
		selections = self.selections()

		def done(res):
			if request != self._request:
				return
			if not isinstance(res, Result) or not res.ok:
				problem = res.message if isinstance(res, Result) else _("Could not load the list.")
				ui.message(problem)
				inform(self, problem, self.GetTitle())
				try:
					self.listbox.SetFocus()
				except Exception:
					log.debugWarning("GitHub for NVDA: could not focus the list", exc_info=True)
				return
			self.items = res.data if isinstance(res.data, list) else []
			self.items = self._without_forgotten(self.items)
			self._labels = [self.label_fn(i) for i in self.items]
			self.filter.ChangeValue("")
			self._loaded = True
			self.apply_filter()
			if self.items:
				text = _("{count} items").format(count=len(self.items))
				if (res.headers or {}).get("X-Truncated"):
					text += ". " + _("Not every item could be loaded. Open the list in your browser to see the rest.")
					if (res.headers or {}).get("X-Problem"):
						text += " " + _("Reason: {reason}").format(reason=res.headers["X-Problem"])
				ui.message(text)
				if not keep_focus:
					self.listbox.SetFocus()
			else:
				ui.message(self._empty_text())

		self.run(lambda: fetch_every_page(self.fetch, selections), done)

	def forget(self, item):
		key = item.get("id") if isinstance(item, dict) else None
		if key is not None:
			self.__dict__.setdefault("_forgotten", {})[key] = time.time()

	def _without_forgotten(self, items):
		forgotten = self.__dict__.get("_forgotten")
		if not forgotten:
			return items
		now = time.time()
		listed = {i.get("id") for i in items if isinstance(i, dict)}
		for key in list(forgotten):
			if key not in listed or now - forgotten[key] > 60:
				forgotten.pop(key, None)
		return [i for i in items if not (isinstance(i, dict) and i.get("id") in forgotten)]

	def reload(self):
		self.load()


def local_fetch(items, per_page=None):

	def fetch(page, selections):
		size = per_page or items_per_page()
		chunk = items[(page - 1) * size: page * size]
		more = len(items) > page * size
		return Result(200, chunk, {"Link": '<local>; rel="next"'} if more else {})

	return fetch


def current_version():
	try:
		return str(addonHandler.getCodeAddon().version)
	except Exception:
		log.debugWarning("GitHub for NVDA: could not read the add-on version", exc_info=True)
		return "unknown"


def whats_new_text():
	return _(
		"""What's New in Version 20270102

Belated Happy New Year 2027! Thank you for being with githubForNVDA. I wish you a year full of good health and success.

Signing in
- You can sign in with GitHub, or with a personal access token (recommended).
- If you are not signed in, opening the add-on shows the sign in window.
- The sign in window shows how long the code is valid.
- The settings have an Allow access to organizations button.

Notifications
- Every new notification begins with New Notification From githubForNVDA.
- Developer notifications and replies are announced when they arrive, and open with the main menu.
- You can choose to hear developer notifications when NVDA starts, or only when you open the add-on.
- There are more kinds of activity notifications, and each download is reported once.
- Sounds are named GitHub Bright, GitHub Classic and GitHub Victory.
- You can add your own sound from an MP3, WAV, M4A, AAC, WMA or FLAC file.
- Press Space on the sound list to hear the chosen sound.

Repositories and releases
- Download Counts is now called Repository Monitor, with new sort orders and release descriptions.
- A release shows its details in read only fields, and Tab and Shift+Tab move through them in order.
- You can press Delete to delete a release in a repository you can write to.
- Bookmarked Repositories is now next to My Repositories in the main menu.

Updates
- The update window offers Update or Remind me later.
- A download window shows the progress with beeps, and can be cancelled.
- The installing window can be cancelled before the installation starts.

Language, windows and logs
- You can choose Tamil as the language. It covers the main menu, buttons and labels.
- Confirmation windows have buttons named after what they do.
- Text boxes are wider.
- The add-on's files are kept in the githubForNVDA folder in your NVDA settings folder.
- Readable log files, with the file and line number of problems, are in its logs folder.
- You can give the log folder an input gesture.

Fixed
- The settings page no longer stops part way with options missing.

Thank you for using githubForNVDA.
Questions and bug reports:
Mahadeesh18@gmail.com or https://github.com/Mahadeesh18"""
	)


class WhatsNewDialog(AccessibleDialog):

	def __init__(self, parent):
		super().__init__(parent, _("What's New in GitHub for NVDA"), (760, 600))
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("&What's new:")), 0, wx.ALL, 5)
		self.text = wx.TextCtrl(
			self, value=whats_new_text(), style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_BESTWRAP,
		)
		sizer.Add(self.text, 1, wx.EXPAND | wx.ALL, 5)
		self.dont_show = None
		self.never = wx.CheckBox(self, label=_("&Don't show again"))
		self.never.SetValue(not should_show())
		sizer.Add(self.never, 0, wx.ALL, 5)
		row = wx.BoxSizer(wx.HORIZONTAL)
		copy = wx.Button(self, label=_("&Copy What's New"))
		copy.Bind(wx.EVT_BUTTON, lambda e: copy_to_clipboard(self.text.GetValue(), _("What's new copied.")))
		row.Add(copy, 0, wx.ALL, 5)
		ok = wx.Button(self, wx.ID_OK, _("&OK"))
		ok.SetDefault()
		ok.Bind(wx.EVT_BUTTON, self._on_ok)
		row.Add(ok, 0, wx.ALL, 5)
		sizer.Add(row, 0, wx.ALIGN_RIGHT)
		self.SetEscapeId(wx.ID_OK)
		self.layout(sizer, focus=self.text)
		self.text.SetInsertionPoint(0)

	def _on_ok(self, event):
		self.dont_show = self.never.GetValue()
		self.EndModal(wx.ID_OK)


def show_whats_new(parent=None):
	dialog = WhatsNewDialog(parent or gui.mainFrame)
	show_modal(dialog)
	if dialog.dont_show is not None:
		set_pref("whatsNewSeenVersion", current_version() if dialog.dont_show else "")


def should_show():
	return get_pref("whatsNewSeenVersion") != current_version()
