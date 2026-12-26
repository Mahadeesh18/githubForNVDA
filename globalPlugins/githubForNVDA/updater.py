# GitHub for NVDA
# Copyright (C) 2025-2026 Mahadeesh and contributors
# This file is covered by the GNU General Public License, version 2.

"""Updates the add-on straight from its GitHub releases."""

import os
import re
import tempfile

import addonHandler
import core as nvdaCore
import globalVars
import gui
import wx
from logHandler import log

from .core import current_version, get_pref, gh, run_async, say

addonHandler.initTranslation()

REPO = "Mahadeesh18/githubForNVDA"
_busy = False


def _numbers(version):
	parts = [int(n) for n in re.findall(r"\d+", str(version))]
	while parts and parts[-1] == 0:
		parts.pop()
	return parts


def _fetch():
	"""Returns (problem, version, download url). version is None when there is nothing newer."""
	res = gh("GET", f"/repos/{REPO}/releases", params={"per_page": 50})
	if res.code == 404:
		return None, None, None
	if not res.ok:
		return res.message, None, None
	stable = [r for r in res.data if not r.get("draft") and not r.get("prerelease")]
	if not stable:
		return None, None, None
	# The highest version, whatever order the releases were made in.
	newest = max(stable, key=lambda r: _numbers(r.get("tag_name", "")))
	tag = newest.get("tag_name", "")
	if _numbers(tag) <= _numbers(current_version()):
		return None, None, None
	for asset in newest.get("assets", []):
		if asset.get("name", "").lower().endswith(".nvda-addon"):
			return None, tag, asset["browser_download_url"]
	return _("The new release has no add-on file."), None, None


def _download(url):
	res = gh("GET", url, auth=False, binary=True, timeout=120)
	if not res.ok:
		return res.message, None
	handle, path = tempfile.mkstemp(suffix=".nvda-addon")
	with os.fdopen(handle, "wb") as f:
		f.write(res.data)
	return None, path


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
	if gui.messageBox(_("Update installed. Restart NVDA now?"), _("GitHub for NVDA"), wx.YES_NO) == wx.YES:
		nvdaCore.restart()


def check(manual=False):
	"""Call on the GUI thread. A manual check also says when there is nothing to do."""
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
		from .notify import alert_sound
		alert_sound()
		if gui.messageBox(text, _("Update available"), wx.YES_NO) == wx.YES:
			_busy = True
			say(_("Downloading the update."))
			run_async(lambda: _download(url), _install)

	run_async(_fetch, done)


def check_on_startup():
	if get_pref("autoUpdate"):
		check()
