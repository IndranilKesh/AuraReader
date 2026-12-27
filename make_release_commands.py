"""
make_release_commands.py
------------------------
Writes RELEASE_COMMANDS.html: every Command Prompt command needed to build and
publish a release, one box per command with its own Copy button, in the exact
order that keeps users safe (version.json is published LAST).

    python make_release_commands.py
    python make_release_commands.py "Short release notes for version.json and GitHub"

The version comes from gui.py (APP_VERSION), so the page always matches the build.
"""
import html
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = "IndranilKesh/AuraReader"
PROJECT_DIR = r"G:\Files"
ISCC = r'"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"'
DEFAULT_NOTES = ("Fixes the Error running JavaScript message and the slowdown of NVDA and the keyboard when "
                 "reopening long saved documents such as books with bookmarks. Long documents now load in sections "
                 "and continue automatically as you read. New Bookmark submenu in the Document menu.")


def app_version() -> str:
    text = open(os.path.join(HERE, "gui.py"), encoding="utf-8").read()
    return re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, re.M).group(1)


def build_parts(v: str, notes: str):
    tag = f"v{v}"
    # The notes are pasted into Command Prompt inside double quotes, so characters
    # that Command Prompt treats specially are removed.
    q = re.sub(r'[&|<>^%]', "", notes.replace('"', "'"))
    return [
        ("Part A. Get ready", "Do these once, at the start. Open Command Prompt (press the Windows key, type cmd, press Enter).", [
            ("Go to your project folder",
             f"Every command below must be run from your project folder. If your folder is not {PROJECT_DIR}, change the path.",
             f"cd /d {PROJECT_DIR}"),
            ("Check Python", "It should print a version number such as Python 3.12.", "python --version"),
            ("Check PyInstaller", "It should print a version number.", "pyinstaller --version"),
            ("Check Git", "It should print a version number.", "git --version"),
            ("Check GitHub CLI is signed in", "It should say you are logged in to github.com. If it does not, run: gh auth login", "gh auth status"),
            ("Install or update the program's libraries", "Wait until it finishes and the prompt comes back.", "pip install -r requirements.txt"),
            ("Run all the tests (recommended)",
             "Prints OK or FAILED for each test file. If one says FAILED, run that file alone to see why, and do not release yet.",
             r'for %f in (dev_tests\test_*.py) do @(python "%f" >nul 2>&1 && echo OK %f || echo FAILED %f)'),
        ]),
        ("Part B. Build the program and the installer", "Run these in order. Each one must finish before you start the next.", [
            ("Update the file checksums",
             "Records the checksums of the help page, licence and audio clips. It prints the files it recorded.",
             "python generate_integrity_manifest.py"),
            ("Build the program with PyInstaller",
             "Takes a few minutes. When it ends you should see: Building COLLECT ... completed successfully.",
             "pyinstaller main.spec --noconfirm --clean"),
            ("Test the built program",
             "Opens AuraReader from the build folder. Try a document, the beep, the Grab Action Key, bookmarks, then close it.",
             r"dist\main\main.exe"),
            ("Build the installer with Inno Setup",
             "Creates Output\\AuraReader-Setup.exe. If it prints an error, send me the error text.",
             f"{ISCC} AuraReader.iss"),
            ("Check the installer exists",
             "You should see AuraReader-Setup.exe, dated now, and tens of megabytes in size.",
             r"dir Output\AuraReader-Setup.exe"),
        ]),
        ("Part C. Publish to GitHub (keep this order)",
         "Order matters. The update notice (version.json) goes online LAST, so nobody is offered an update whose installer is not online yet.", [
            ("Look at what will be uploaded", "Check the list of changed files makes sense. Do not worry about the dist, build and Output folders: they are ignored.", "git status"),
            ("Add all changes", "Adds your code changes. version.json is still the old one at this point, on purpose.", "git add -A"),
            ("Save the changes", "Makes one commit.", f'git commit -m "AuraReader {v}"'),
            ("Upload the code to GitHub", "Wait until it finishes.", "git push origin main"),
            (f"Create the GitHub release {tag} with the installer",
             f"The tag must be exactly {tag}. This uploads Output\\AuraReader-Setup.exe as the release file.",
             f'gh release create {tag} "Output\\AuraReader-Setup.exe" --repo {REPO} --target main --title "AuraReader {v}" --notes "{q}"'),
            ("Check the release", f"It must list AuraReader-Setup.exe as an asset.", f"gh release view {tag} --repo {REPO}"),
            ("Write version.json",
             "Reads the version from gui.py, checks that everything agrees, and records the installer's checksum. If it prints STOP, read the message and fix it first.",
             f'python update_version_json.py "{q}"'),
            ("Add version.json", "Only this one file.", "git add version.json"),
            ("Save version.json", "Makes the second commit.", f'git commit -m "version.json for {v}"'),
            ("Publish the update notice",
             "From the moment this finishes, every copy of AuraReader that checks for updates is offered this version.",
             "git push origin main"),
            ("Verify the update from the outside",
             "Downloads version.json and the installer exactly as the program does and checks them. It must end with: Everything checks out.",
             "python verify_release.py"),
        ]),
        ("Part D. If something goes wrong", "Use these only when needed.", [
            ("Replace the installer of an existing release",
             "First rebuild: run the PyInstaller step and the Inno Setup step from Part B again. Then run this. Afterwards repeat the last five steps of Part C: Write version.json, Add version.json, Save version.json, Publish the update notice, and Verify.",
             f'gh release upload {tag} "Output\\AuraReader-Setup.exe" --repo {REPO} --clobber'),
            ("See the update notice users are reading right now", "Shows the live version.json.",
             f"curl -s https://raw.githubusercontent.com/{REPO}/main/version.json"),
            ("Read the installer log of a failed update (on the PC that failed)",
             "Shows what the installer did during an update started from inside AuraReader.",
             r'type "%TEMP%\AuraReader-update\setup.log"'),
            ("Take back a wrong update notice, step 1",
             "Undoes the last commit (for example a wrong version.json). Users stop being offered the update after you push.",
             "git revert --no-edit HEAD"),
            ("Take back a wrong update notice, step 2", "Publishes the undo.", "git push origin main"),
        ]),
    ]


def render(v: str, notes: str) -> str:
    parts = build_parts(v, notes)
    n = 0
    body = []
    toc = []
    for pi, (title, intro, steps) in enumerate(parts):
        pid = f"part{pi + 1}"
        toc.append(f'<li><a href="#{pid}">{html.escape(title)}</a></li>')
        body.append(f'<section aria-labelledby="{pid}-h"><h2 id="{pid}-h"><span id="{pid}"></span>{html.escape(title)}</h2>'
                    f'<p>{html.escape(intro)}</p>')
        for (name, what, cmd) in steps:
            n += 1
            body.append(
                f'<div class="step"><h3 id="s{n}-h">Step {n}. {html.escape(name)}</h3>'
                f'<p id="s{n}-d">{html.escape(what)}</p>'
                f'<pre tabindex="0" aria-labelledby="s{n}-h"><code id="cmd{n}">{html.escape(cmd)}</code></pre>'
                f'<button type="button" class="copy" data-target="cmd{n}" data-step="{n}" '
                f'aria-label="Copy the command for step {n}: {html.escape(name, quote=True)}">Copy step {n}</button></div>')
        body.append("</section>")
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>AuraReader {v}: release commands</title>
<meta name="claude:search" content="Step by step Command Prompt commands to build and release AuraReader {v} to GitHub with PyInstaller and Inno Setup. Every command is in its own box with a Copy button. Also called release checklist or build guide.">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<style>
:root {{ --bg:#fafaf7; --fg:#1b1b1b; --muted:#555; --card:#ffffff; --line:#cfcfc6; --accent:#0b5cad; --accent-fg:#ffffff; --code-bg:#f0f0ea; --ok:#146c2e;
  box-sizing:border-box; padding-top:env(safe-area-inset-top,0px); padding-bottom:env(safe-area-inset-bottom,0px); }}
@media (prefers-color-scheme: dark) {{ :root:not([data-theme="light"]) {{ --bg:#16171a; --fg:#ececec; --muted:#b0b0b0; --card:#1f2024; --line:#3a3b40; --accent:#6db2ff; --accent-fg:#0b0b0b; --code-bg:#101114; --ok:#6fdc8c; }} }}
:root[data-theme="dark"] {{ --bg:#16171a; --fg:#ececec; --muted:#b0b0b0; --card:#1f2024; --line:#3a3b40; --accent:#6db2ff; --accent-fg:#0b0b0b; --code-bg:#101114; --ok:#6fdc8c; }}
html {{ scroll-padding-top:env(safe-area-inset-top,0px); }}
body {{ margin:0; background:var(--bg); color:var(--fg); font:18px/1.55 system-ui, "Segoe UI", Arial, sans-serif; }}
main {{ max-width:60rem; margin:0 auto; padding:1rem; }}
h1 {{ font-size:1.7rem; margin:.5rem 0; }}
h2 {{ font-size:1.35rem; margin:2rem 0 .3rem; border-bottom:2px solid var(--line); padding-bottom:.2rem; }}
h3 {{ font-size:1.1rem; margin:0 0 .2rem; }}
.step {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:.8rem 1rem; margin:.9rem 0; }}
.step p {{ margin:.2rem 0 .5rem; color:var(--muted); }}
pre {{ margin:.3rem 0 .6rem; padding:.7rem .8rem; background:var(--code-bg); border:1px solid var(--line); border-radius:8px; overflow-x:auto; }}
code {{ font:16px/1.4 Consolas, "Cascadia Mono", monospace; white-space:pre; }}
button.copy {{ font:inherit; font-weight:600; padding:.5rem 1.1rem; border-radius:8px; border:2px solid var(--accent); background:var(--accent); color:var(--accent-fg); cursor:pointer; min-height:44px; }}
button.copy:focus-visible, pre:focus-visible, a:focus-visible {{ outline:3px solid var(--fg); outline-offset:2px; }}
button.copy.done {{ background:var(--ok); border-color:var(--ok); color:var(--accent-fg); }}
#status {{ position:sticky; top:0; z-index:5; background:var(--bg); padding:.4rem 0; min-height:1.6rem; font-weight:600; color:var(--ok); }}
a {{ color:var(--accent); }}
.note {{ background:var(--card); border:1px solid var(--line); border-left:6px solid var(--accent); border-radius:6px; padding:.6rem .9rem; }}
</style>
</head>
<body>
<main>
<h1>AuraReader {v}: release commands</h1>
<p id="status" role="status" aria-live="polite"></p>
<div class="note">
<p><strong>How to use this page.</strong> Each command has its own box and its own Copy button. Choose the Copy button, switch to Command Prompt, paste with Control V (or right-click), press Enter, wait for it to finish, then come back for the next step. Run one command at a time, in order, and do not skip Part C’s order: the update notice is published last on purpose.</p>
<p>The release notes used in the steps below: “{html.escape(re.sub(r"[&|<>^%]", "", notes.replace(chr(34), chr(39))))}”</p>
</div>
<nav aria-label="Parts of this page"><h2>Contents</h2><ul>{"".join(toc)}</ul></nav>
{"".join(body)}
</main>
<script>
(function () {{
  var status = document.getElementById('status');
  function say(text) {{ status.textContent = ''; setTimeout(function () {{ status.textContent = text; }}, 30); }}
  function selectNode(node) {{
    try {{ var r = document.createRange(); r.selectNodeContents(node); var s = window.getSelection(); s.removeAllRanges(); s.addRange(r); }} catch (e) {{}}
  }}
  function legacyCopy(text) {{
    try {{
      var ta = document.createElement('textarea');
      ta.value = text; ta.setAttribute('readonly', '');
      ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      var ok = document.execCommand('copy');
      document.body.removeChild(ta);
      return ok;
    }} catch (e) {{ return false; }}
  }}
  function copy(text) {{
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      return navigator.clipboard.writeText(text).then(function () {{ return true; }}, function () {{ return legacyCopy(text); }});
    }}
    return Promise.resolve(legacyCopy(text));
  }}
  document.addEventListener('click', function (e) {{
    var btn = e.target.closest && e.target.closest('button.copy');
    if (!btn) {{ return; }}
    var node = document.getElementById(btn.getAttribute('data-target'));
    var step = btn.getAttribute('data-step');
    copy(node.textContent).then(function (ok) {{
      if (ok) {{
        btn.textContent = 'Copied step ' + step;
        btn.classList.add('done');
        say('Copied the command for step ' + step + '.');
        setTimeout(function () {{ btn.textContent = 'Copy step ' + step; btn.classList.remove('done'); }}, 2500);
      }} else {{
        selectNode(node);
        say('Could not copy automatically. The command for step ' + step + ' is selected: press Control C to copy it.');
      }}
    }});
  }});
}})();
</script>
</body>
</html>
'''


def main():
    notes = sys.argv[1].strip() if len(sys.argv) > 1 and sys.argv[1].strip() else DEFAULT_NOTES
    v = app_version()
    out = os.path.join(HERE, "RELEASE_COMMANDS.html")
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(render(v, notes))
    print(f"RELEASE_COMMANDS.html written for version {v}")


if __name__ == "__main__":
    main()
