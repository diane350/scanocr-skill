"""Where the app keeps its settings and private files, shared by the window and the command line.

``scanocr-typeset.json`` (the app's old name, so remembered readings carry over) holds the
window's fields and remembered readings, and the settings the command line reads too:

    "ingest_py":     path of ingest.py (the offline OCR and ScanTailor steps)
    "ingest_python": the Python that runs it (default: python3 on Linux, py -3 / python on Windows)
"""
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

CONFIG = Path(os.environ.get('APPDATA', Path.home()) if sys.platform == 'win32' else
              os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'scanocr'
SETTINGS = CONFIG.parent / 'scanocr-typeset.json'
DEFAULT_INGEST = Path.home() / '.claude' / 'skills' / 'ingest-readings' / 'scripts' / 'ingest.py'


def settings_path():
    """The settings file; SCANOCR_SETTINGS overrides it (tests, a second profile)."""
    return Path(os.environ.get('SCANOCR_SETTINGS') or SETTINGS)


def checked(saved):
    """Settings as the app expects them, whatever the file held (an old version's, a
    hand-edited one's, another program's). Keys it does not know are kept."""
    saved = saved if isinstance(saved, dict) else {}
    for key, kind in (('readings', dict), ('recent', list), ('fields', dict), ('presets', dict)):
        if not isinstance(saved.get(key), kind):
            saved[key] = kind()
    saved['readings'] = {k: v for k, v in saved['readings'].items() if isinstance(v, dict)}
    saved['recent'] = [p for p in saved['recent'] if isinstance(p, str)]
    saved['presets'] = {k: v for k, v in saved['presets'].items() if isinstance(v, dict)}
    return saved


def load():
    try:
        return checked(json.loads(settings_path().read_text(encoding='utf-8')))
    except (OSError, ValueError):
        return checked({})


def save(data):
    """Written whole under another name first, so a crash can't leave half a file."""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + '.part')
    part.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(part, path)


def update(**changes):
    """Read, change some top-level keys, write back (keeps everything else)."""
    data = load()
    data.update(changes)
    save(data)
    return data


def ingest_command(data=None):
    """[python, ingest.py] as set in the settings (or SCANOCR_INGEST / SCANOCR_INGEST_PYTHON);
    SystemExit with what to do when ingest.py is not there."""
    data = load() if data is None else data
    script = Path(os.environ.get('SCANOCR_INGEST') or data.get('ingest_py') or DEFAULT_INGEST).expanduser()
    if not script.is_file():
        raise SystemExit(f'ingest.py not found at {script}. Set its path: scanocr presets --set-ingest PATH '
                         '(or "ingest_py" in ' + str(settings_path()) + ').')
    py = os.environ.get('SCANOCR_INGEST_PYTHON') or data.get('ingest_python')
    if py:                                      # e.g. "py -3" or a full path
        return [*shlex.split(py, posix=sys.platform != 'win32'), str(script)]
    if sys.platform == 'win32':
        return (['py', '-3'] if shutil.which('py') else ['python']) + [str(script)]
    # the system Python, as ingest.py's own #! line: it has pikepdf and ocrmypdf, a venv may not
    return ['python3', str(script)]


def write_private(path, text):
    """Write a key so that only this user can read it, from the moment the file exists
    (written and then chmod-ed, it was readable by others in between)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    part = path.with_name(path.name + '.part')
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(part, path)
