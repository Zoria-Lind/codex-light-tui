"""Decode Windows console input across read boundaries."""

import codecs
from ctypes import byref, wintypes

from textual import constants
from textual._xterm_parser import XTermParser
from textual.drivers import win32


class UnicodeEventMonitor(win32.EventMonitor):
    def run(self):
        parser = XTermParser(debug=constants.DEBUG)
        decoder = codecs.getincrementaldecoder("utf-16-le")(errors="replace")
        console = win32.GetStdHandle(win32.STD_INPUT_HANDLE)
        records = (win32.INPUT_RECORD * 1024)()
        count = wintypes.DWORD()

        try:
            while not self.exit_event.is_set():
                for event in parser.tick():
                    self.process_event(event)
                if win32.wait_for_handles([console], 100) is None:
                    continue
                if not win32.KERNEL32.ReadConsoleInputW(console, byref(records), len(records), byref(count)):
                    raise OSError("ReadConsoleInputW failed")
                chars = []
                size = None
                for record in records[:count.value]:
                    if record.EventType == 1:  # KEY_EVENT
                        key = record.Event.KeyEvent
                        if key.bKeyDown and not (key.dwControlKeyState and key.wVirtualKeyCode == 0):
                            chars.append(key.uChar.UnicodeChar)
                    elif record.EventType == 4:  # WINDOW_BUFFER_SIZE_EVENT
                        size = record.Event.WindowBufferSizeEvent.dwSize
                # A 1024-record batch can end between the two halves of an emoji.
                text = decoder.decode("".join(chars).encode("utf-16-le", "surrogatepass"))
                if text:
                    for event in parser.feed(text):
                        self.process_event(event)
                if size is not None:
                    self.on_size_change(size.X, size.Y)
        except Exception as error:
            self.app.log.error("EVENT MONITOR ERROR", error)


def install_unicode_monitor():
    # Textual's WindowsDriver looks this up when starting its input thread.
    win32.EventMonitor = UnicodeEventMonitor
