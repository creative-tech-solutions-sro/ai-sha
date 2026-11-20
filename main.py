"""AISHA Android WebView client.

A lightweight Android APK that wraps the AISHA SPA as a WebView,
connecting to an AISHA server on the same LAN.
"""

from kivy.app import App
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.webview import WebView
from kivy.uix.textinput import TextInput
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.core.window import Window
from kivy.clock import Clock
from kivy.utils import platform


class AishaWebView(BoxLayout):
    """Main layout with URL bar and WebView."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "vertical"

        # URL bar
        url_bar = BoxLayout(orientation="horizontal", size_hint_y=None, height="50dp")
        self.url_input = TextInput(
            text="http://192.168.1.7:8756",
            multiline=False,
            size_hint_x=0.8,
        )
        go_btn = Button(text="Connect", size_hint_x=0.2)
        go_btn.bind(on_press=self._on_connect)
        url_bar.add_widget(self.url_input)
        url_bar.add_widget(go_btn)
        self.add_widget(url_bar)

        # Status label
        self.status = Label(text="Connecting...", size_hint_y=None, height="30dp")
        self.add_widget(self.status)

        # WebView
        self.webview = WebView()
        self.add_widget(self.webview)

        # Load initial URL
        Clock.schedule_once(lambda dt: self._load_url(), 1)

    def _on_connect(self, instance):
        url = self.url_input.text.strip()
        if not url.startswith("http://") and not url.startswith("https://"):
            url = "http://" + url
        self._load_url(url)

    def _load_url(self, url=None):
        if url is None:
            url = self.url_input.text.strip()
            if not url.startswith("http://") and not url.startswith("https://"):
                url = "http://" + url
        self.status.text = f"Loading {url}..."
        self.webview.url = url
        Clock.schedule_once(lambda dt: setattr(self.status, "text", f"Loaded {url}"), 2)


class AishaApp(App):
    """AISHA Android WebView client app."""

    def build(self):
        Window.clearcolor = (0.027, 0.035, 0.059, 1)  # Dark background
        return AishaWebView()


if __name__ == "__main__":
    AishaApp().run()
