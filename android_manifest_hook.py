"""Register the native playback service after p4a renders AndroidManifest.xml.

Buildozer 1.5's extra_manifest_application_arguments inserts attributes into
the opening application tag, not child elements. A p4a packaging hook works
with cached distributions and avoids modifying the upstream build tools.
"""
from pathlib import Path
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
ANDROID = "http://schemas.android.com/apk/res/android"
SERVICE = "org.koteuka404.pymusic.PlaybackForegroundService"


def register_playback_service(manifest_path, fragment_path):
    manifest_path = Path(manifest_path)
    # Preserve declared namespace prefixes, especially android and tools.
    for _, (prefix, uri) in ET.iterparse(manifest_path, events=("start-ns",)):
        if not prefix.startswith("ns") or not prefix[2:].isdigit():
            ET.register_namespace(prefix, uri)
    ET.register_namespace("android", ANDROID)
    tree = ET.parse(manifest_path)
    root = tree.getroot()
    app = root.find("application")
    if root.tag != "manifest" or app is None:
        raise ValueError("Generated manifest has no application element")
    fragment = Path(fragment_path).read_text(encoding="utf-8")
    wrapper = ET.fromstring(f'<root xmlns:android="{ANDROID}">{fragment}</root>')
    node = wrapper.find("service")
    key = f"{{{ANDROID}}}name"
    if len(wrapper) != 1 or node is None or node.get(key) != SERVICE:
        raise ValueError("Unexpected playback service fragment")
    if node.get(f"{{{ANDROID}}}exported") != "false":
        raise ValueError("Playback service must not be exported")
    if node.get(f"{{{ANDROID}}}foregroundServiceType") != "mediaPlayback":
        raise ValueError("Playback service must declare mediaPlayback")
    for old in app.findall("service"):
        if old.get(key) == SERVICE:
            app.remove(old)
    app.append(node)
    temp = manifest_path.with_suffix(".xml.tmp")
    try:
        tree.write(temp, encoding="utf-8", xml_declaration=True)
        validated = ET.parse(temp).getroot()
        if len([s for s in validated.findall("application/service")
                if s.get(key) == SERVICE]) != 1:
            raise ValueError("Playback service validation failed")
        temp.replace(manifest_path)
    finally:
        if temp.exists():
            temp.unlink()


def after_apk_build(toolchain):
    # p4a executes this hook in the selected distribution directory, after
    # parse_args_and_make_package and before invoking Gradle.
    path = Path.cwd() / "src" / "main" / "AndroidManifest.xml"
    register_playback_service(path, ROOT / "android_media_service.xml")
    print("[PyMusic] AndroidManifest validated: native mediaPlayback service")
