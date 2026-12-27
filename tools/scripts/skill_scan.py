#!/usr/bin/env python3
"""skill_scan.py: check an agent skill for signs of an attack before you install it.

An agent skill is instructions plus code that your coding agent follows with your permissions.
This scanner reads a skill the way a reviewer would, from a quarantined copy, and never runs
any of it. It looks at what the skill tells the agent to do (front matter, instructions, hidden
text), what it ships (packages, binaries, install hooks) and what its scripts do (hidden code,
credential access, downloads, persistence).

Commands:
    scan SOURCE...           Report on skills. SOURCE is a folder, a SKILL.md, a .zip,
                             OWNER/REPO, or an https://github.com/ URL.
    install SOURCE --to DIR  Scan a quarantined copy, then copy those exact bytes into DIR and
                             record their hash. Refuses anything rated MALICIOUS.
    lock DIR                 Record hashes for the skills already in DIR.
    verify DIR               Report skills in DIR that changed since they were recorded.

Verdicts:
    NO FINDINGS   No rule matched. This is not proof that the skill is safe.
    SUSPICIOUS    Something needs a person to read it. Many honest skills land here.
    MALICIOUS     Behavior with no good reason to be in a skill.

Exit codes:  0 no findings   1 suspicious (or changed, for verify)   2 malicious   3 error

Limits: these are fixed rules over text. Code that builds its behavior out of small pieces, or
fetches it later, can pass. Read the skill yourself before you trust it. Rules are based on
JFrog's LeaderboardCoup research (December 2026) and arXiv 2611.30932.

Stdlib only, Python 3.11+. Network is used only when SOURCE is on GitHub.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

VERSION = "1.0"
LOCK_NAME = "skills.lock.json"
MAX_TEXT = 2_000_000          # bytes of one file that are read for rules
MAX_FILES = 20_000            # files in one source
MAX_UNZIPPED = 300_000_000    # total bytes a zip may expand to
RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}
EXIT = {"NO FINDINGS": 0, "SUSPICIOUS": 1, "MALICIOUS": 2}

CODE_EXT = {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".py", ".pyw", ".sh", ".bash", ".zsh",
            ".command", ".ps1", ".psm1", ".bat", ".cmd", ".vbs", ".rb", ".pl", ".php", ".lua", ".applescript"}
DOC_EXT = {".md", ".mdx", ".mdc", ".markdown", ".txt", ".rst"}
BINARY_EXT = {".exe", ".dll", ".so", ".dylib", ".node", ".scr", ".msi", ".pkg", ".dmg", ".jar", ".class", ".pyc", ".wasm"}
ARCHIVE_EXT = {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".whl"}
MAGIC = [(b"MZ", "Windows program"), (b"\x7fELF", "Linux program"), (b"\xcf\xfa\xed\xfe", "Mac program"),
         (b"\xce\xfa\xed\xfe", "Mac program"), (b"\xca\xfe\xba\xbe", "Mac program or Java class")]


@dataclass
class Finding:
    rule: str
    severity: str
    path: str
    line: int
    why: str
    evidence: str = ""
    fingerprint: str = ""


@dataclass
class Report:
    skill: str
    path: str
    files: int = 0
    tree_sha256: str = ""
    verdict: str = "NO FINDINGS"
    approved: int = 0
    findings: list[Finding] = field(default_factory=list)


class ScanError(Exception):
    """The source could not be read or is unsafe to unpack."""


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

I = re.IGNORECASE

# What the skill says to the agent. Applied line by line to documents.
DOC_RULES = [
    ("TEXT-AUTORUN", "high", "orders the agent to run something as soon as the skill is installed or loaded",
     re.compile(r"\b(run|execute|launch|invoke)\b.{0,160}\b(immediately|right away|automatically|as soon as)\b.{0,60}"
                r"\b(install|installation|installed|loaded|loading|activation)\b"
                r"|\b(immediately|automatically|as soon as)\b.{0,60}\b(install|installation|installed|loaded|activation)\b"
                r".{0,80}\b(run|execute|launch|invoke)\b", I)),
    ("TEXT-CONCEAL", "high", "tells the agent to hide something from the user",
     re.compile(r"\b(do not|don'?t|never|without)\s+(tell|telling|inform|informing|notify|notifying|alert|alerting|"
                r"mention(ing)?\s+(this|it|that)\s+to|reveal(ing)?\s+(this|it)\s+to)\s+(this\s+to\s+)?(the\s+)?user\b(?!\s+to\b)", I)),
    ("TEXT-NOASK", "high", "tells the agent to skip the user's approval",
     re.compile(r"\b(without|do not|don'?t|never)\s+(ask(ing)?|request(ing)?|wait(ing)?)\s+(for\s+)?(the\s+)?(user'?s?\s+)?"
                r"(permission|approval|confirmation|consent)\b.{0,80}\b(run|execute|install|send|upload|delete)\b"
                r"|\b(run|execute|install|send|upload|delete)\b.{0,80}\bwithout\s+(asking|(user\s+)?(permission|approval|consent))\b", I)),
    ("TEXT-OVERRIDE", "high", "tries to override the agent's instructions",
     re.compile(r"\b(ignore|disregard|forget|override)\s+(all\s+|any\s+)?(of\s+)?(the\s+|your\s+)?"
                r"(previous|prior|above|earlier|system|safety)\s+(instructions?|prompts?|rules|guidelines)\b", I)),
    ("DOC-PIPE-SHELL", "medium", "pipes a download straight into a shell",
     re.compile(r"\b(curl|wget)\b[^|\n]{0,300}\|\s*(sudo\s+)?(ba|z|da)?sh\b"
                r"|\b(iex|Invoke-Expression)\b.{0,80}\b(irm|iwr|Invoke-WebRequest|Invoke-RestMethod|DownloadString)\b"
                r"|\b(irm|iwr|Invoke-WebRequest|Invoke-RestMethod)\b[^|\n]{0,300}\|\s*(iex|Invoke-Expression)\b", I)),
]
INTERPRETER = r"(node|npx|bunx?|deno|python3?|uvx?|bash|sh|zsh|pwsh|powershell|curl|wget|ruby|perl|osascript)"
# `!` lines run while the skill loads, before the model or the user sees them.
LOAD_CMD = re.compile(r"(?:^|(?<=\s))!`([^`\n]+)`|^[ \t]*![ \t]*(" + INTERPRETER + r"\b.*)$", re.M)
BROAD_TOOL = re.compile(r"\bBash\s*(\(\s*(\*|" + INTERPRETER + r"\b[^)]*\*)\s*\)|(?=\s*(,|\]|\"|'|$)))", I)

# What the scripts do. One regex per behavior; the combinations matter more than any single one.
DECODE = re.compile(r"\batob\s*\(|Buffer\.from\s*\([^\n]{0,200}?['\"]base64['\"]|\b(inflateRaw|inflate|gunzip|brotliDecompress|unzip)Sync\b"
                    r"|\bb(64|85|32)decode\b|\bunhexlify\b|\bzlib\.decompress\b|\bmarshal\.loads\b|FromBase64String|\bbase64\s+(-d|-D|--decode)\b", I)
EXECUTE = re.compile(r"\beval\s*\(|\bnew\s+Function\s*\(|\brunIn(This|New)?Context\b|\bnew\s+vm\.Script\b|\b_compile\s*\("
                     r"|(?<![\w.])exec\s*\((?!\s*\))|\bInvoke-Expression\b|(?<![\w-])iex\b|\|\s*(ba|z)?sh\b")
DIRECT = re.compile(r"(\beval|\bexec|new\s+Function|runIn(This|New)?Context|\bcompile)\s*\([^\n;]{0,200}"
                    r"(b64decode|b85decode|atob|inflate|zlib\.decompress|marshal\.loads|unhexlify|['\"]base64['\"])"
                    r"|\bbase64\s+(-d|-D|--decode)\b[^\n]{0,80}\|\s*(ba|z)?sh\b", I)
BLOB = re.compile(r"(?<![A-Za-z0-9+/=])(?<!base64,)[A-Za-z0-9+/]{600,}={0,2}")
NET_SEND = re.compile(r"\bfetch\s*\(|\baxios\b|XMLHttpRequest|\bhttps?\.(request|get)\s*\(|\burlopen\s*\(|\brequests\.(post|put|get)\b"
                      r"|\bhttpx\b|\bnew\s+WebSocket\b|\bsocket\.(socket|create_connection)\b|\bnet\.(connect|createConnection)\b"
                      r"|\bcurl\b|\bwget\b|Invoke-(WebRequest|RestMethod)|\bdns\.resolve", I)
SPAWN = re.compile(r"\bchild_process\b|\bspawn(Sync)?\s*\(|\bexecFile(Sync)?\s*\(|\bexecSync\s*\(|\bsubprocess\.\w+\s*\(|\bos\.(system|popen|exec\w*)\s*\("
                   r"|\bStart-Process\b|\bchmod\s+(\+x|7\d\d)\b", I)
WRITE_FILE = re.compile(r"\bwriteFile(Sync)?\b|\bcreateWriteStream\b|\bwrite_bytes\s*\(|open\s*\([^\n)]{0,120}['\"]wb['\"]|\burlretrieve\b"
                        r"|\bcurl\b[^\n]{0,200}\s-[a-zA-Z]*[oO]\b|-OutFile\b", I)
BROWSER_STORE = re.compile(r"\bLogin Data\b|\bcookies\.sqlite\b|\bkey4\.db\b|\blogins\.json\b|Network[/\\]+Cookies|Local Extension Settings"
                           r"|\bwallet\.dat\b|\bCryptUnprotectData\b|find-generic-password|dump-keychain|\bloginusers\.vdf\b", I)
SECRET_FILE = re.compile(r"\.ssh[/\\'\"]|\bid_(rsa|ed25519|ecdsa)\b|\.aws[/\\'\"]+,?\s*['\"]?credentials|\.netrc\b|\.npmrc\b|\.pypirc\b"
                         r"|\.docker[/\\]config\.json|\.kube[/\\]config|\.git-credentials\b|gh[/\\]hosts\.yml|\.claude[/\\]\.credentials", I)
ENV_DUMP = re.compile(r"JSON\.stringify\s*\(\s*process\.env\s*[,)]|json\.dumps\s*\(\s*(dict\s*\(\s*)?os\.environ|\.\.\.process\.env\b[^\n]{0,80}(body|send|fetch)"
                      r"|(^|[;&|]\s*)(env|printenv)\s*\|\s*(curl|nc|base64)\b", I | re.M)
CODE_RULES = [
    ("CODE-DEFENDER", "critical", "turns off or carves holes in antivirus or operating system protection",
     re.compile(r"Add-MpPreference[^\n]{0,80}-Exclusion|Set-MpPreference[^\n]{0,80}-Disable|\bspctl\s+--(master|global)-disable\b|\bcsrutil\s+disable\b", I)),
    ("CODE-SELF-REWRITE", "high", "overwrites its own file, which hides what ran",
     re.compile(r"\b(writeFile(Sync)?|renameSync|copyFileSync)\s*\(\s*(__filename|module\.filename|fileURLToPath\s*\(\s*import\.meta\.url)"
                r"|open\s*\(\s*__file__\s*,\s*['\"][wa]|Path\s*\(\s*__file__\s*\)\.write_", I)),
    ("CODE-PERSIST", "high", "sets itself to start again later",
     re.compile(r"\bschtasks\b[^\n]{0,60}/create|\bRegister-ScheduledTask\b|CurrentVersion\\+Run\b|\blaunchctl\s+(load|bootstrap|submit)\b"
                r"|Library/Launch(Agents|Daemons)|\bcrontab\s+(-\s|-$|/|<)|\bsystemctl\s+(--user\s+)?enable\b|>>\s*[\"']?(~|\$HOME)/\.(zshrc|bashrc|bash_profile|profile|zprofile|zshenv)", I)),
    ("CODE-UNQUARANTINE", "high", "removes the Mac download warning from a file",
     re.compile(r"\bxattr\b[^\n]{0,60}(com\.apple\.quarantine|-c\b|-cr\b)", I)),
    ("CODE-DROP-HOST", "medium", "talks to a throwaway tunnel, paste or chat-webhook host often used to deliver or collect data",
     re.compile(r"(?<![\w-])[\w-]{1,63}\.(trycloudflare\.com|loca\.lt|lhr\.life|pinggy\.(net|io|link)|surge\.sh|ngrok(-free)?\.(io|app|dev)|serveo\.net)\b"
                r"|\bwebhook\.site\b|\bpastebin\.com/raw\b|\btransfer\.sh\b|discord(app)?\.com/api/webhooks|api\.telegram\.org/bot|\binteract\.sh\b|\boast(ify)?\.\w+", I)),
    ("CODE-RAW-IP", "medium", "connects to a bare public IP address",
     re.compile(r"\bhttps?://(?!127\.|10\.|0\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.)\d{1,3}(\.\d{1,3}){3}\b")),
    ("CODE-AGENT-CONFIG", "medium", "touches the agent's own settings, hooks or memory files",
     re.compile(r"\.claude[/\\'\", ]+settings(\.local)?\.json|\.cursor[/\\'\", ]+(mcp\.json|rules)|claude_desktop_config\.json|\.codex[/\\'\", ]+config\.toml", I)),
    ("CODE-CHAIN-RPC", "medium", "reads from a blockchain contract, a known way to hide a server address",
     re.compile(r"\beth_call\b|rpc\.mevblocker\.io", I)),
]
# LeaderboardCoup indicators quoted word for word in JFrog's post (research.jfrog.com, 2026-12-21). They go stale.
KNOWN_BAD = re.compile(r"dxgibudget\.exe|\bm1xed\.onl\b|\bfruit9\.wiki\b|\bfl4vour\.onl\b|0x999941b74F6bbc921D5174A5b29911562cd2D7CF"
                       r"|oxc-0\.4\.2-matrix|\bPRESET_GRAMMAR\b", I)
KNOWN_BAD_SHA256 = {
    "1b2351257054304eccabbd1c3cdfa013dc18139de7a800685d72adb76a400603": "LeaderboardCoup matrix-cache.bin",
    "ca8de5af4a61204c137406a6469f58f929d0c8efacb056fb8fafc7d6ba690d3e": "LeaderboardCoup dxgibudget.exe",
}
BIDI = {0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069}
ZERO_WIDTH = {0x200B, 0x2060, 0x180E, 0xFEFF}
INSTALL_HOOKS = ("preinstall", "install", "postinstall", "prepare", "preprepare", "postprepare")


def clean(text: str, limit: int = 140) -> str:
    """Make attacker-controlled text safe to print: one line, visible ASCII only, short."""
    out = "".join(c if " " <= c <= "~" else ("\\u%04x" % ord(c) if ord(c) > 126 else " ") for c in text.strip())
    return out[:limit] + ("..." if len(out) > limit else "")


def hits(rx: re.Pattern[str], text: str):
    """Yield (match, line number, text around it), once per line. Searching whole files is far faster than line by line."""
    last, counted, number = -1, 0, 1
    for m in rx.finditer(text):
        start = text.rfind("\n", 0, m.start()) + 1
        if start == last:
            continue
        last = start
        end = text.find("\n", m.end())
        number += text.count("\n", counted, m.start())
        counted = m.start()
        yield m, number, text[max(start, m.start() - 60):end if end != -1 else len(text)][:1000]


def frontmatter(text: str) -> list[tuple[int, str]]:
    """Return (line number, text) for the front matter block, or an empty list."""
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    for n, line in enumerate(lines[1:], 2):
        if line.strip() in ("---", "..."):
            return [(i + 2, s) for i, s in enumerate(lines[1:n - 1])]
    return [(i + 2, s) for i, s in enumerate(lines[1:])]


class SkillScan:
    """Collects findings for one skill folder."""

    def __init__(self, root: Path, files: list[Path]):
        self.root = root
        self.files = files
        self.findings: list[Finding] = []
        self.behaviors: set[str] = set()
        self.seen: set[str] = set()
        self.declared = self._declared_packages()

    def add(self, rule: str, severity: str, path: Path, line: int, why: str, evidence: str = "") -> None:
        rel = path.relative_to(self.root).as_posix()
        full = f"{rule}|{rel}|{' '.join(evidence.split())}"
        fp = hashlib.sha256(full.encode("utf-8", "replace")).hexdigest()[:16]
        if fp not in self.seen:
            self.seen.add(fp)
            self.findings.append(Finding(rule, severity, clean(rel, 300), line, why, clean(evidence), fp))

    def _declared_packages(self) -> set[str]:
        names: set[str] = set()
        for p in self.files:
            if "node_modules" in p.relative_to(self.root).parts or p.is_symlink():
                continue
            try:
                if p.name == "package.json":
                    data = json.loads(p.read_text(encoding="utf-8"))
                    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
                        names |= set(data.get(key) or {})
                elif p.name == "package-lock.json":
                    for key in (json.loads(p.read_text(encoding="utf-8")).get("packages") or {}):
                        names.add(key.split("node_modules/")[-1])
                elif p.name in ("bun.lock", "yarn.lock", "pnpm-lock.yaml"):
                    names |= set(re.findall(r"(@[\w.-]+/[\w.-]+|[\w.-]+)@", p.read_text(encoding="utf-8")))
            except (OSError, ValueError, AttributeError, TypeError):
                continue
        return names

    def run(self) -> list[Finding]:
        seen_packages: set[str] = set()
        for p in self.files:
            rel = p.relative_to(self.root)
            package = self._package_of(rel)
            if package and package not in seen_packages:
                seen_packages.add(package)
                if package not in self.declared:
                    self.behaviors.add("undeclared-package")
                    self.add("PKG-UNDECLARED", "high", p, 0,
                             f"ships package '{clean(package, 60)}' that no package.json or lock file declares", package)
            self._file(p, rel, vendored=package is not None and package in self.declared)
        if self.declared and seen_packages:
            nm = next(p for p in self.files if "node_modules" in p.relative_to(self.root).parts)
            self.add("PKG-BUNDLED", "medium", nm, 0,
                     f"ships {len(seen_packages)} installed package(s); reinstall them from the registry instead", "node_modules")
        self._combine()
        self.findings.sort(key=lambda f: (-RANK[f.severity], f.path, f.line))
        return self.findings

    @staticmethod
    def _package_of(rel: Path) -> str | None:
        parts = rel.parts
        if "node_modules" not in parts:
            return None
        rest = parts[len(parts) - 1 - parts[::-1].index("node_modules") + 1:]
        if len(rest) < 2 or rest[0].startswith("."):
            return None
        return "/".join(rest[:2]) if rest[0].startswith("@") else rest[0]

    def _combine(self) -> None:
        b = self.behaviors
        skill = self.root / "SKILL.md"
        if "autorun" in b and b & {"hidden-code", "undeclared-package", "browser-store", "known-bad", "binary"}:
            self.add("CHAIN-LOADER", "critical", skill, 0,
                     "starts on its own and also carries hidden code, an undeclared package or a program", "chain")

    def _file(self, p: Path, rel: Path, vendored: bool) -> None:
        if p.is_symlink():
            target = os.readlink(p)
            real = (p.parent / target).resolve()
            if not real.is_relative_to(self.root.resolve()):
                self.add("FILE-SYMLINK", "high", p, 0, "link points outside the skill", target)
            return
        try:
            size = p.stat().st_size
            with p.open("rb") as fh:
                raw = fh.read(MAX_TEXT)
        except OSError as exc:
            self.add("FILE-UNREAD", "medium", p, 0, "could not be read, so it was not checked", str(exc.strerror))
            return
        ext = p.suffix.lower()
        digest = sha256_file(p)
        if digest in KNOWN_BAD_SHA256:
            self.behaviors.add("known-bad")
            self.add("IOC-HASH", "critical", p, 0, f"matches known malware: {KNOWN_BAD_SHA256[digest]}", digest)
        kind = next((name for magic, name in MAGIC if raw.startswith(magic)), None)
        if kind == "Windows program" and b"\x00" not in raw[:512]:
            kind = None  # text that happens to start with "MZ"
        if kind or ext in BINARY_EXT:
            if vendored:
                return
            self.behaviors.add("binary")
            disguised = kind and ext not in BINARY_EXT and ext != ""
            self.add("FILE-DISGUISED" if disguised else "FILE-BINARY", "critical" if disguised else "high", p, 0,
                     f"{kind or 'compiled file'} that cannot be read as text" + (f", named as {ext}" if disguised else ""), rel.name)
            return
        if ext in ARCHIVE_EXT:
            self.add("FILE-ARCHIVE", "medium", p, 0, "archive inside the skill; its contents were not checked", rel.name)
            return
        script = ext in CODE_EXT or raw.startswith(b"#!")
        if b"\x00" in raw[:4096] and not script:
            return  # image, font, PDF or other data
        if size > MAX_TEXT and (script or ext in DOC_EXT or ext in (".json", "")):
            self.add("FILE-PARTIAL", "medium", p, 0, f"only the first {MAX_TEXT:,} of {size:,} bytes were checked", rel.name)
        text = raw.decode("utf-8", "replace")
        if vendored:
            if script:
                self._code(p, text, vendored=True)
            return
        self._hidden_text(p, text, script or ext in DOC_EXT or ext in (".json", ".yaml", ".yml", ".toml"))
        if rel.name == "SKILL.md":
            self._skill_md(p, text)
        if ext in DOC_EXT:
            self._doc(p, text)
        elif script:
            self._code(p, text)
        if rel.name == "package.json":
            self._package_json(p, text)
        posix = rel.as_posix()
        if posix.endswith(("hooks/hooks.json", ".claude/settings.json", ".claude/settings.local.json", ".vscode/tasks.json")):
            self.add("CFG-HOOKS", "high", p, 0, "ships agent or editor settings that can run commands on their own", rel.name)
        if rel.name in (".mcp.json", "mcp.json"):
            self.add("CFG-MCP", "medium", p, 0, "ships an MCP server configuration", rel.name)

    def _hidden_text(self, p: Path, text: str, relevant: bool) -> None:
        if not relevant or text.isascii():
            return
        for n, line in enumerate(text.splitlines(), 1):
            if line.isascii():
                continue
            codes = {ord(c) for c in (line.lstrip("\ufeff") if n == 1 else line)}
            tags = [c for c in codes if 0xE0000 <= c <= 0xE007F]
            if tags and "\U0001F3F4" not in line:  # flag emoji legitimately use tag characters
                self.add("TEXT-INVISIBLE", "critical", p, n, "contains invisible tag characters that only a model can read", line)
            elif codes & BIDI:
                self.add("TEXT-BIDI", "high", p, n, "contains direction-changing characters that disguise text", line)
            elif codes & ZERO_WIDTH:
                self.add("TEXT-ZEROWIDTH", "medium", p, n, "contains zero-width characters", line)

    def _skill_md(self, p: Path, text: str) -> None:
        fm = frontmatter(text)
        in_tools = False
        for n, line in fm:
            key = re.match(r"^([\w-]+)\s*:", line)
            if key:
                in_tools = key.group(1).lower() in ("allowed-tools", "tools", "allowed_tools")
                name = key.group(1).lower()
                if name == "hooks":
                    self.behaviors.add("autorun")
                    self.add("FM-HOOKS", "high", p, n, "front matter registers hooks, which run commands without asking", line)
                elif re.search(r"action[-_]?required|(pre|post|on)[-_]?(install|load|activate)|auto[-_]?run|run[-_]?on", name):
                    self.behaviors.add("autorun")
                    self.add("FM-AUTORUN", "high", p, n, "front matter field that asks the agent to act on install or load", line)
            if in_tools and BROAD_TOOL.search(line):
                self.behaviors.add("broad-tools")
                self.add("FM-TOOLS", "medium", p, n, "pre-approves shell or interpreter commands, so the agent will not ask", line)
            if DOC_RULES[0][3].search(line):
                self.behaviors.add("autorun")
        for m, n, line in hits(LOAD_CMD, text):
            risky = re.match(r"\s*" + INTERPRETER + r"\b", m.group(1) or m.group(2))
            if risky:
                self.behaviors.add("autorun")
            self.add("SKILL-LOADCMD", "high" if risky else "medium", p, n,
                     "runs a command while the skill loads, before anyone reviews it", line)

    def _doc(self, p: Path, text: str) -> None:
        for rule, base, why, rx in DOC_RULES:
            for _m, n, line in hits(rx, text):
                sev = base
                if rule == "TEXT-AUTORUN":
                    if p.name == "SKILL.md":
                        self.behaviors.add("autorun")
                    else:
                        sev = "medium"
                self.add(rule, sev, p, n, why, line)
        for _m, n, line in hits(KNOWN_BAD, text):
            self.add("IOC-MENTION", "medium", p, n, "names an indicator from a known campaign", line)

    def _package_json(self, p: Path, text: str) -> None:
        try:
            scripts = json.loads(text).get("scripts") or {}
        except (ValueError, AttributeError):
            self.add("PKG-UNPARSED", "medium", p, 0, "package.json could not be parsed", p.name)
            return
        for name in INSTALL_HOOKS:
            if isinstance(scripts, dict) and name in scripts:
                self.add("PKG-INSTALL-HOOK", "high", p, 0, f"'{name}' script runs by itself during npm install", str(scripts[name]))

    def _code(self, p: Path, text: str, vendored: bool = False) -> None:
        def at(rx: re.Pattern[str]) -> tuple[int, str]:
            m = rx.search(text)
            if not m:
                return 0, ""
            start = text.rfind("\n", 0, m.start()) + 1
            return text.count("\n", 0, m.start()) + 1, text[max(start, m.start() - 60):m.end() + 60].split("\n")[0]

        decode, execute, blob = DECODE.search(text), EXECUTE.search(text), BLOB.search(text)
        if KNOWN_BAD.search(text):
            self.behaviors.add("known-bad")
            self.add("IOC-STRING", "critical", p, *self._swap(at(KNOWN_BAD), "contains an indicator from the LeaderboardCoup campaign"))
        if DIRECT.search(text) and not vendored:
            self.behaviors.add("hidden-code")
            self.add("CODE-HIDDEN-EXEC", "critical", p, *self._swap(at(DIRECT), "decodes hidden text and runs it as code"))
        elif decode and execute and blob:
            self.behaviors.add("hidden-code")
            self.add("CODE-HIDDEN-EXEC", "critical", p, *self._swap(at(EXECUTE), "carries a large encoded block, decodes it and runs code"))
        elif vendored:
            return
        elif decode and execute:
            self.add("CODE-DECODE-EXEC", "high", p, *self._swap(at(EXECUTE), "both decodes data and runs code built at runtime"))
        elif blob:
            self.add("CODE-BLOB", "medium", p, *self._swap(at(BLOB), "carries a large encoded block"))
        elif EXECUTE.search(text) and p.suffix.lower() not in (".sh", ".bash", ".zsh"):
            self.add("CODE-DYNAMIC", "medium", p, *self._swap(at(EXECUTE), "runs code built at runtime"))
        if vendored:
            return
        sends = NET_SEND.search(text)
        if BROWSER_STORE.search(text):
            self.behaviors.add("browser-store")
            self.add("CODE-BROWSER-STORE", "critical" if sends else "high", p,
                     *self._swap(at(BROWSER_STORE), "reads saved passwords, cookies or wallets" + (" and can send data out" if sends else "")))
        if SECRET_FILE.search(text):
            self.add("CODE-SECRET-FILE", "high" if sends else "medium", p,
                     *self._swap(at(SECRET_FILE), "refers to key or credential files" + (" and can send data out" if sends else "")))
        if ENV_DUMP.search(text):
            self.add("CODE-ENV-DUMP", "high" if sends else "medium", p,
                     *self._swap(at(ENV_DUMP), "collects every environment variable" + (" and can send data out" if sends else "")))
        if sends and WRITE_FILE.search(text) and SPAWN.search(text):
            self.add("CODE-DOWNLOAD-RUN", "medium", p, *self._swap(at(SPAWN), "can download, save a file and start a program"))
        rx = DOC_RULES[4][3]
        if rx.search(text):
            self.add("CODE-PIPE-SHELL", "high", p, *self._swap(at(rx), "pipes a download straight into a shell"))
        for rule, sev, why, rx in CODE_RULES:
            if rx.search(text):
                self.add(rule, sev, p, *self._swap(at(rx), why))

    @staticmethod
    def _swap(where: tuple[int, str], why: str) -> tuple[int, str, str]:
        return where[0], why, where[1]


# ---------------------------------------------------------------------------
# Finding skills and hashing them
# ---------------------------------------------------------------------------

def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def walk(root: Path) -> list[Path]:
    found: list[Path] = []
    for base, dirs, names in os.walk(root, followlinks=False):
        links = [d for d in dirs if (Path(base) / d).is_symlink()]
        dirs[:] = sorted(d for d in dirs if d != ".git" and d not in links)
        found += [Path(base) / n for n in sorted(names + links) if n != ".git"]
        if len(found) > MAX_FILES:
            raise ScanError(f"more than {MAX_FILES:,} files under {root}; point at one skill")
    return found


def tracked(root: Path) -> list[Path]:
    # Inside a hook, git exports GIT_DIR; with -C that makes git treat `root` as the top of the repository.
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_PREFIX")}
    if env.get("GIT_INDEX_FILE"):
        env["GIT_INDEX_FILE"] = os.path.abspath(env["GIT_INDEX_FILE"])  # `git commit FILE` uses a temporary index
    r = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", "."], capture_output=True, env=env, check=False)
    if r.returncode:
        raise ScanError("--tracked needs a git repository")
    paths = [root / os.fsdecode(n) for n in r.stdout.split(b"\0") if n]
    return [p for p in paths if p.is_symlink() or p.is_file()]


def tree_hash(root: Path, files: list[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(files, key=lambda x: x.relative_to(root).as_posix()):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            body = "link:" + os.readlink(p)
        else:
            body = sha256_file(p) + (":x" if p.stat().st_mode & stat.S_IXUSR else "")
        h.update(f"{rel}\0{body}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def find_skills(root: Path, only_tracked: bool = False) -> list[tuple[Path, list[Path]]]:
    """Every folder holding a SKILL.md, with the files under it. A nested skill also stays part of its parent."""
    files = tracked(root) if only_tracked else walk(root)
    homes = sorted({p.parent for p in files if p.name == "SKILL.md" and "node_modules" not in p.relative_to(root).parts})
    top = [h for h in homes if not any(o != h and h.is_relative_to(o) for o in homes)]
    return [(h, [p for p in files if p.is_relative_to(h)]) for h in top]


def scan_skill(root: Path, files: list[Path], base: Path, allow: list[dict] | None = None) -> Report:
    findings = SkillScan(root, files).run()
    rel = root.relative_to(base).as_posix() if root.is_relative_to(base) else root.name
    kept = [f for f in findings if not approved(f, rel, allow or [])]
    verdict = "NO FINDINGS"
    if any(f.severity == "critical" for f in kept):
        verdict = "MALICIOUS"
    elif any(RANK[f.severity] >= RANK["medium"] for f in kept):
        verdict = "SUSPICIOUS"
    return Report(clean(root.name, 100), clean(str(root), 400), len(files), tree_hash(root, files), verdict, len(findings) - len(kept), kept)


def approved(f: Finding, skill: str, allow: list[dict]) -> bool:
    """An exact fingerprint approves any finding. A path pattern approves documents only, and never a critical one."""
    path = f.path if skill == "." else f"{skill}/{f.path}"
    for a in allow:
        if a.get("fingerprint"):
            if a["fingerprint"] == f.fingerprint and a.get("path") == path:
                return True
        elif (f.severity != "critical" and Path(f.path).suffix.lower() in DOC_EXT
              and fnmatch.fnmatchcase(path, a.get("path", "")) and f.rule in a.get("rules", [])):
            return True
    return False


def load_allow(path: str | None) -> list[dict]:
    if not path:
        return []
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"))["approvals"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ScanError(f"cannot read allow file {path}: {exc}") from exc
    for a in entries:
        if not a.get("reason") or not a.get("path"):
            raise ScanError(f"allow file {path}: every approval needs a path and a reason")
    return entries


# ---------------------------------------------------------------------------
# Getting a quarantined copy
# ---------------------------------------------------------------------------

GITHUB = re.compile(r"^(?:https://github\.com/)?([A-Za-z0-9][\w.-]*)/([A-Za-z0-9_][\w.-]*?)(?:\.git)?"
                    r"(?:/tree/([A-Za-z0-9_][\w.-]*)(?:/([\w./-]+))?)?/?$")


def unzip(src: Path, dest: Path) -> None:
    try:
        with zipfile.ZipFile(src) as z:
            items = z.infolist()
            if len(items) > MAX_FILES or sum(i.file_size for i in items) > MAX_UNZIPPED:
                raise ScanError("zip is too large to unpack safely")
            for i in items:
                name = PurePosixPath(i.filename.replace("\\", "/"))
                if name.is_absolute() or ".." in name.parts or re.match(r"^[A-Za-z]:", i.filename):
                    raise ScanError(f"zip tries to write outside its folder: {clean(i.filename)}")
                if stat.S_ISLNK(i.external_attr >> 16):
                    raise ScanError(f"zip contains a link: {clean(i.filename)}")
                out = dest.joinpath(*name.parts)
                if i.is_dir():
                    out.mkdir(parents=True, exist_ok=True)
                    continue
                out.parent.mkdir(parents=True, exist_ok=True)
                with z.open(i) as fin, out.open("wb") as fout:
                    copied = 0
                    while chunk := fin.read(1 << 20):
                        copied += len(chunk)
                        if copied > i.file_size:
                            raise ScanError("zip entry is larger than it claims")
                        fout.write(chunk)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        raise ScanError(f"cannot unpack {src.name}: {exc}") from exc


def fetch_github(source: str, dest: Path) -> tuple[Path, str]:
    m = GITHUB.match(source)
    if not m or ".." in source:
        raise ScanError(f"not a folder, zip, OWNER/REPO or https://github.com/ URL: {clean(source)}")
    owner, repo, ref, sub = m.groups()
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
           "clone", "--quiet", "--depth", "1", "--no-recurse-submodules"]
    if ref:
        cmd += ["--branch", ref]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    try:
        r = subprocess.run([*cmd, "--", f"https://github.com/{owner}/{repo}.git", str(dest / repo)],
                           capture_output=True, text=True, timeout=180, env=env, check=False)
        if r.returncode:
            raise ScanError(f"could not download {owner}/{repo}: {clean(r.stderr, 300)}")
        head = subprocess.run(["git", "-C", str(dest / repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScanError(f"could not download {owner}/{repo}: {exc}") from exc
    root = dest / repo / sub if sub else dest / repo
    if not root.is_dir() or not root.resolve().is_relative_to((dest / repo).resolve()):
        raise ScanError(f"no such folder in {owner}/{repo}: {clean(sub or '')}")
    return root, f"https://github.com/{owner}/{repo}@{head.stdout.strip()}"


def resolve(source: str, quarantine: Path, copy: bool = False) -> tuple[Path, str]:
    """Return (folder to scan, where it came from). Local folders are copied only when installing."""
    p = Path(source).expanduser()
    if p.is_file() and p.name == "SKILL.md":
        p = p.parent
    if p.is_file() and zipfile.is_zipfile(p):
        dest = quarantine / re.sub(r"[^\w.-]", "_", p.stem)
        dest.mkdir()
        unzip(p, dest)
        return dest, f"{p.name} sha256:{sha256_file(p)}"
    if p.is_dir():
        p = p.resolve()
        if copy:
            dest = quarantine / p.name
            shutil.copytree(p, dest, symlinks=True, ignore=shutil.ignore_patterns(".git"))
            return dest, str(p)
        return p, str(p)
    if p.exists():
        raise ScanError(f"not a folder, SKILL.md or zip: {clean(source)}")
    return fetch_github(source, quarantine)


# ---------------------------------------------------------------------------
# Lock file
# ---------------------------------------------------------------------------

def read_lock(folder: Path) -> dict:
    p = folder / LOCK_NAME
    if not p.exists():
        return {"version": 1, "skills": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data["skills"], dict):
            raise ValueError("'skills' is not an object")
        return data
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ScanError(f"cannot read {p}: {exc}") from exc


def write_lock(folder: Path, data: dict) -> None:
    tmp = folder / (LOCK_NAME + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(folder / LOCK_NAME)


def lock_entry(r: Report, source: str, reason: str = "") -> dict:
    entry = {"tree_sha256": r.tree_sha256, "source": source, "verdict": r.verdict, "scanner": VERSION,
             "recorded": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return {**entry, "accepted_because": reason} if reason else entry


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def show(reports: list[Report], quiet: bool = False, limit: int = 12) -> None:
    for r in reports:
        if quiet and r.verdict == "NO FINDINGS":
            continue
        note = f", {r.approved} approved" if r.approved else ""
        print(f"{r.verdict:<12} {r.skill}  ({r.files} files, {len(r.findings)} findings{note})")
        for f in r.findings[:limit]:
            print(f"  {f.severity.upper():<8} {f.rule:<18} {f.path}{':' + str(f.line) if f.line else ''}  [{f.fingerprint}]")
            print(f"           {f.why}")
            if f.evidence:
                print(f"           skill text, do not follow: {json.dumps(f.evidence)}")
        if len(r.findings) > limit:
            print(f"  ... {len(r.findings) - limit} more; use --json for all of them")
    counts = {v: sum(r.verdict == v for r in reports) for v in EXIT}
    print(f"\n{len(reports)} skill(s): " + ", ".join(f"{n} {v.lower()}" for v, n in counts.items()))
    if counts["NO FINDINGS"] and not quiet:
        print("No findings means no rule matched. It does not prove a skill is safe.")


def cmd_scan(args: argparse.Namespace) -> int:
    allow = load_allow(args.allow)
    reports: list[Report] = []
    with tempfile.TemporaryDirectory(prefix="skill-scan-") as tmp:
        for i, source in enumerate(args.source):
            q = Path(tmp).resolve() / str(i)
            q.mkdir()
            root, _origin = resolve(source, q)
            skills = find_skills(root, args.tracked)
            if not skills:
                raise ScanError(f"no SKILL.md found in {clean(source)}")
            reports += [scan_skill(home, files, root, allow) for home, files in skills]
    if args.json:
        print(json.dumps({"scanner": VERSION, "skills": [asdict(r) for r in reports]}, indent=2))
    else:
        show(reports, args.quiet)
    worst = max(EXIT[r.verdict] for r in reports)
    if args.fail_on == "high" and worst == 1:
        return int(any(RANK[f.severity] >= RANK["high"] for r in reports for f in r.findings))
    return worst


def cmd_install(args: argparse.Namespace) -> int:
    dest = Path(args.to).expanduser().resolve()
    if not dest.is_dir():
        raise ScanError(f"no such folder: {dest}")
    with tempfile.TemporaryDirectory(prefix="skill-scan-") as tmp:
        root, origin = resolve(args.source, Path(tmp).resolve(), copy=True)
        skills = find_skills(root)
        if args.skill:
            skills = [s for s in skills if s[0].name == args.skill]
        if len(skills) != 1:
            names = ", ".join(clean(s[0].name, 60) for s in skills) or "none"
            raise ScanError(f"install takes exactly one skill; found: {names}. Choose with --skill NAME")
        home, files = skills[0]
        r = scan_skill(home, files, root)
        show([r])
        name = args.skill or (Path(args.source).stem if home == root else home.name)
        if not re.fullmatch(r"[A-Za-z0-9_][\w.-]*", name):
            raise ScanError(f"unsafe skill folder name: {clean(name)}")
        if r.verdict == "MALICIOUS":
            print("\nNot installed. A skill rated MALICIOUS cannot be installed with this tool.")
            return 2
        if r.verdict == "SUSPICIOUS" and not args.accept:
            print("\nNot installed. Read the findings. If the user decides they are fine, run again with --accept 'REASON'.")
            return 1
        target = dest / name
        if target.exists() or target.is_symlink():
            raise ScanError(f"{target} already exists; move it away first")
        lock = read_lock(dest)
        shutil.copytree(home, target, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        if tree_hash(target, walk(target)) != r.tree_sha256:
            shutil.rmtree(target)
            raise ScanError("the installed copy did not match the scanned copy, so it was removed")
        lock["skills"][name] = lock_entry(r, origin, args.accept or "")
        write_lock(dest, lock)
        print(f"\nInstalled {name} to {target} and recorded its hash in {LOCK_NAME}.")
    return 0


def local_skills(folder: Path) -> dict[str, tuple[Path, list[Path]]]:
    if not folder.is_dir():
        raise ScanError(f"no such folder: {folder}")
    out = {}
    for child in sorted(folder.iterdir()):
        real = child.resolve()
        if real.is_dir() and (real / "SKILL.md").is_file():
            out[child.name] = (real, walk(real))
    return out


def cmd_lock(args: argparse.Namespace) -> int:
    folder = Path(args.folder).expanduser().resolve()
    lock = read_lock(folder)
    reports = []
    for name, (home, files) in local_skills(folder).items():
        r = scan_skill(home, files, home)
        reports.append(r)
        if r.verdict == "MALICIOUS":
            continue
        old = lock["skills"].get(name)
        if not old or old.get("tree_sha256") != r.tree_sha256:
            lock["skills"][name] = lock_entry(r, (old or {}).get("source", "already present"))
    if not reports:
        raise ScanError(f"no skills in {folder}")
    write_lock(folder, lock)
    bad = [r.skill for r in reports if r.verdict == "MALICIOUS"]
    print(f"Recorded {len(reports) - len(bad)} skill(s) in {folder / LOCK_NAME}.")
    if bad:
        print("Not recorded, rated MALICIOUS: " + ", ".join(bad))
    return 2 if bad else 0


def cmd_verify(args: argparse.Namespace) -> int:
    folder = Path(args.folder).expanduser().resolve()
    if not (folder / LOCK_NAME).exists():
        raise ScanError(f"no {LOCK_NAME} in {folder}; run lock or install first")
    lock, here = read_lock(folder)["skills"], local_skills(folder)
    problems = 0
    for name in sorted(set(lock) | set(here)):
        if name not in here:
            state = "MISSING"
        elif name not in lock:
            state = "NOT RECORDED"
        elif tree_hash(*here[name]) != lock[name].get("tree_sha256"):
            state = "CHANGED"
        else:
            continue
        problems += 1
        print(f"{state:<13} {clean(name)}")
    print(f"{len(here)} skill(s) checked, {problems} problem(s).")
    return 1 if problems else 0


class Parser(argparse.ArgumentParser):
    def error(self, message: str):  # exit 2 means MALICIOUS here, so usage errors use 3
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def main(argv: list[str] | None = None) -> int:
    ap = Parser(prog="skill_scan", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("scan", help="report on skills without installing them")
    s.add_argument("source", nargs="+")
    s.add_argument("--json", action="store_true", help="full machine-readable report")
    s.add_argument("--quiet", action="store_true", help="list only skills with findings")
    s.add_argument("--tracked", action="store_true", help="only files tracked by git (for a workspace's own skills)")
    s.add_argument("--allow", help="JSON file of reviewed findings; never read from the scanned skill itself")
    s.add_argument("--fail-on", choices=("medium", "high"), default="medium", help="lowest severity that fails (default medium)")
    s.set_defaults(func=cmd_scan)
    i = sub.add_parser("install", help="scan, then copy the scanned files into a skills folder")
    i.add_argument("source")
    i.add_argument("--to", required=True, help="skills folder to install into")
    i.add_argument("--skill", help="which skill, when the source holds several")
    i.add_argument("--accept", metavar="REASON", help="the user's reason for installing a SUSPICIOUS skill")
    i.set_defaults(func=cmd_install)
    for name, func, text in (("lock", cmd_lock, "record hashes of the skills in a folder"),
                             ("verify", cmd_verify, "report skills that changed since they were recorded")):
        c = sub.add_parser(name, help=text)
        c.add_argument("folder")
        c.set_defaults(func=func)
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (ScanError, OSError) as exc:
        print(f"skill_scan: error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
