import time

import addonHandler
import globalPluginHandler
import gui
import scriptHandler
import ui
import wx
from gui.settingsDialogs import NVDASettingsDialog
from logHandler import log

addonHandler.initTranslation()

from .core import _, clean_old_logs, diary, open_log_folder, problem_recorder

from .core import close_session, has_token, register_prefs, shutdown


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	scriptCategory = _("GitHub for NVDA")

	def __init__(self):
		super().__init__()
		if hasattr(log, "addHandler"):
			log.addHandler(problem_recorder)
		clean_old_logs()
		diary("GitHub for NVDA started.")
		self._open = False
		self._quiet_until = 0.0
		self._prefsItem = None
		register_prefs()
		from .notify import GitHubSettingsPanel
		NVDASettingsDialog.categoryClasses.append(GitHubSettingsPanel)
		self._panel = GitHubSettingsPanel
		from .notify import monitor
		self._monitor = monitor
		monitor.start()
		self._addPreferencesMenuItem()
		from .services import counts_watcher as watcher
		watcher.wake.clear()
		watcher.stopping = False
		watcher.start()
		self._updateTimer = wx.CallLater(3000, self._startupUpdateCheck)

	def event_valueChange(self, obj, nextHandler):
		from .core import own_progress_bars
		if getattr(obj, "windowHandle", None) in own_progress_bars:
			return
		nextHandler()

	def _startupUpdateCheck(self):
		from .services import check_on_startup
		check_on_startup()
		from .services import find_developer
		find_developer()
		from .services import activity_watcher as activity
		activity.start()
		from .services import listener
		listener.start()

	def _addPreferencesMenuItem(self):
		try:
			tray = gui.mainFrame.sysTrayIcon
			self._prefsItem = tray.preferencesMenu.Append(wx.ID_ANY, _("GitHub for NVDA"))
			tray.Bind(wx.EVT_MENU, self._onPreferencesMenuItem, self._prefsItem)
		except Exception:
			self._prefsItem = None
			log.debugWarning("GitHub for NVDA: could not add the Preferences menu item", exc_info=True)

	def _removePreferencesMenuItem(self):
		if self._prefsItem is None:
			return
		try:
			tray = gui.mainFrame.sysTrayIcon
			tray.Unbind(wx.EVT_MENU, source=self._prefsItem)
			tray.preferencesMenu.Remove(self._prefsItem)
		except Exception:
			log.debugWarning("GitHub for NVDA: could not remove the Preferences menu item", exc_info=True)
		self._prefsItem = None

	def _onPreferencesMenuItem(self, event):
		wx.CallAfter(self._guard, self._open_main_menu)

	def terminate(self):
		try:
			self._removePreferencesMenuItem()
			self._monitor.stop()
			self._updateTimer.Stop()
			if hasattr(log, "removeHandler"):
				log.removeHandler(problem_recorder)
			from .services import listener
			listener.stop()
			from .services import feedback_watcher
			feedback_watcher.stop()
			from .services import activity_watcher as activity
			activity.stop()
			from .services import counts_watcher as watcher
			watcher.stop()
			if self._panel in NVDASettingsDialog.categoryClasses:
				NVDASettingsDialog.categoryClasses.remove(self._panel)
			shutdown()
			close_session()
		except Exception:
			log.error("GitHub for NVDA: error while shutting down", exc_info=True)
		super().terminate()

	def _guard(self, function):
		from .core import open_window_count
		if self._open or open_window_count() or time.monotonic() < self._quiet_until:
			ui.message(_("GitHub for NVDA is already open."))
			return
		self._open = True
		started = time.monotonic()
		try:
			function()
			if time.monotonic() - started < 1.0:
				self._quiet_until = time.monotonic() + 2.0
		except Exception:
			log.error("GitHub for NVDA: window failed", exc_info=True)
			ui.message(_("Something went wrong. See the NVDA log for details."))
		finally:
			self._open = False

	def _open_main_menu(self):
		from .notify import open_main_dialog
		try:
			from .core import should_show, show_whats_new
			if should_show():
				show_whats_new(gui.mainFrame)
		except Exception:
			log.error("GitHub for NVDA: the What's New window failed", exc_info=True)
		open_main_dialog()

	@scriptHandler.script(
		description=_("Opens the GitHub for NVDA main menu"),
	)
	def script_openMainMenu(self, gesture):
		wx.CallAfter(self._guard, self._open_main_menu)

	@scriptHandler.script(
		description=_("Announces how many unread GitHub notifications you have"),
	)
	def script_unreadNotifications(self, gesture):
		if not has_token():
			ui.message(_("Set your GitHub token first."))
			return
		from .notify import announce_unread
		announce_unread()

	@scriptHandler.script(
		description=_("Opens the GitHub for NVDA log folder"),
	)
	def script_openLogFolder(self, gesture):
		wx.CallAfter(open_log_folder)

	@scriptHandler.script(
		description=_("Opens the What's New page"),
	)
	def script_showWhatsNew(self, gesture):
		from .core import show_whats_new
		wx.CallAfter(self._guard, lambda: show_whats_new(gui.mainFrame))
