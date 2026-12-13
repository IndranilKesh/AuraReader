"""Adds  RestartApplications=no  to the [Setup] section of AuraReader.iss (once).
Reason: the in-app updater starts the new version itself; without this, Windows' Restart
Manager could ALSO restart the old one and two copies might open. Safe to run twice."""
import os, sys
path = sys.argv[1] if len(sys.argv) > 1 else "AuraReader.iss"
text = open(path, encoding="utf-8", newline="").read()
if "RestartApplications=" in text:
    print("Nothing to do: RestartApplications is already set in", path); sys.exit(0)
nl = "\r\n" if "\r\n" in text else "\n"
anchor = "SolidCompression=yes"
if anchor not in text:
    sys.exit("STOP: could not find the line SolidCompression=yes in " + path + ". Add the line RestartApplications=no under [Setup] by hand.")
text = text.replace(anchor, anchor + nl + "RestartApplications=no", 1)
open(path, "w", encoding="utf-8", newline="").write(text)
print("Added RestartApplications=no to", path)
