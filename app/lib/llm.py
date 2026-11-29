"""One door to the model that writes the notes and the answers ([llm] in the config).

Two kinds of provider:
- "claude": the user's own Claude subscription, through their Claude Code command-line program (the default).
- "openai": any service that speaks the OpenAI chat-completions format: DeepSeek, Qwen, OpenAI, Claude's own API, a
  model on this Mac (Ollama, LM Studio)... The user gives its address, key and model names. Which model, and how well
  it does, is theirs to choose: nothing here is tuned to one.

Both give complete() for one reply, stream() for a reply as it is written, and problem() for why it cannot run.
"""
import http.client
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

# Claude runs from a folder outside any repository, with its own system prompt instead of Claude
# Code's: with the default one (and a repository around it) the model acts as a coding agent and
# writes tool calls into answers. Tools are Claude Code's defaults;
# web search and fetch are pre-approved where an answer may be checked online.
SANDBOX = Path.home() / "Library" / "Caches" / "meeting-copilot" / "claude-cwd"
SYSTEM_PROMPT = ("You are a live meeting assistant built into a meeting app, not a coding assistant: this is not a "
                 "software task. Follow the instructions in the user's message exactly and output only what they "
                 "ask for.")
BASE_ARGS = ["--system-prompt", SYSTEM_PROMPT, "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
             "--disable-slash-commands", "--no-session-persistence"]
WEB_TOOLS = ["--allowedTools", "WebSearch", "WebFetch"]
KEY_ENV = "MEETING_COPILOT_API_KEY"
USER_AGENT = "meeting-copilot"
DEFAULT_KEY_FILE = "~/.config/meeting-copilot/api_key"


def sandbox():
    SANDBOX.mkdir(parents=True, exist_ok=True)
    return str(SANDBOX)


class LLMError(Exception):
    """The model gave no reply: the text says why (for the log)."""


# A long-lived Claude token (`claude setup-token`), pasted in the app's Settings and kept in the login keychain:
# the sign-in of Claude Code expires (2026-11-20: five meetings without notes), the token lasts a year.
TOKEN_SERVICE, TOKEN_ACCOUNT = "claude-meeting", "claude-setup-token"
def security():
    """/usr/bin/security, or the tests' fake keychain (MEETING_COPILOT_BIN, as every other tool)."""
    import config
    return config.tool("security", "/usr/bin/security")
# What Claude Code says when its sign-in or token is not accepted (matched in its error text only: a stream's
# result message and stderr, never the reply or the whole output, where ids and web pages hold anything).
AUTH_ERRORS = ("authentication_error", "invalid api key", "please run /login", "oauth token has expired",
               "invalid bearer token", "not logged in", "token has been revoked", "invalid authentication")


TOKEN_CHARS = re.compile(r"^[A-Za-z0-9._~+/=-]{20,400}$")
TOKEN_MARK = "~/.config/meeting-copilot/claude-token-saved"   # no secret: says a token was saved, for a locked keychain


def clean_token(text):
    """A pasted token without any whitespace: one copied from a terminal can be wrapped onto two lines."""
    return "".join((text or "").split())


def token_mark():
    return Path(os.path.expanduser(TOKEN_MARK))


def _mark(saved):
    """Note whether a token is saved (the keychain may be locked when the engine needs to know)."""
    try:
        if saved:
            token_mark().parent.mkdir(parents=True, exist_ok=True)
            token_mark().touch()
        else:
            token_mark().unlink(missing_ok=True)
    except OSError:
        pass


def save_token(token):
    """Keep `token` in the login keychain, readable by `security` (the engine) without a prompt: as safe as the
    Claude Code sign-in it replaces, no safer (any program the user runs could read either). It goes to
    `security -i` on stdin: arguments can be listed by other programs. None when saved, else why not:
    "not_a_token" or "keychain" (locked, refused, no answer). Saved means read back: `security -i` exits 0 and
    names no "error" when the keychain refuses ("SecKeychainItemCreateFromContent ...: User interaction is not
    allowed."). Whitespace inside it (a wrapped line) is left out."""
    token = clean_token(token)
    if not TOKEN_CHARS.match(token):
        return "not_a_token"
    line = (f"add-generic-password -U -s {TOKEN_SERVICE} -a {TOKEN_ACCOUNT} -T {security()} "
            f"-l \"claude-meeting (Claude token)\" -w \"{token}\"\n")
    try:
        r = subprocess.run([security(), "-i"], input=line, capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return "keychain"
    if r.returncode != 0 or "error" in (r.stderr or "").lower():
        return "keychain"
    if keychain_token() != token:
        return "keychain"
    _mark(True)
    return None


def clear_token():
    """True when no token is left in the keychain."""
    try:
        r = subprocess.run([security(), "delete-generic-password", "-s", TOKEN_SERVICE, "-a", TOKEN_ACCOUNT],
                           capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return False
    if r.returncode not in (0, NOT_FOUND):
        return False
    _mark(False)
    return True


def token_saved():
    """True or False; None when the keychain did not answer (locked, too slow)."""
    try:
        code = subprocess.run([security(), "find-generic-password", "-s", TOKEN_SERVICE, "-a", TOKEN_ACCOUNT],
                              capture_output=True, text=True, timeout=5).returncode
    except (subprocess.TimeoutExpired, OSError):
        return None
    return True if code == 0 else False if code == NOT_FOUND else None


NOT_FOUND = 44          # security's exit code when there is no such item


def keychain_token():
    """The token saved by the app, "" when there is none, None when the keychain could not be read (locked after
    a wake, too slow to answer): then the token read before is kept."""
    try:
        r = subprocess.run([security(), "find-generic-password", "-s", TOKEN_SERVICE, "-a", TOKEN_ACCOUNT, "-w"],
                           capture_output=True, text=True, timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if r.returncode == NOT_FOUND:
        return ""
    return r.stdout.strip() if r.returncode == 0 else None


class _Background:
    """Checks that take a while (a short call, a process, a request) run on a thread of their own, one per slot
    at a time: the engine's main loop never waits for one. checking() says one is running; the provider's next
    problem() gives its verdict."""

    def _start(self, run, wait=False, before=None, slot="probe"):
        """Start `run` in `slot` unless one runs there already (then `before`, what marks it started, is not
        called either); `wait`: until it ends."""
        with self._lock:                   # seen idle and started as one step: two threads never start two
            thread = getattr(self, slot)
            if thread is None or not thread.is_alive():
                if before:
                    before()
                thread = threading.Thread(target=run, daemon=True)
                setattr(self, slot, thread)
                thread.start()
        if wait:
            thread.join()

    def unsure(self):
        return False

    def retry_now(self):
        pass

    def checking(self):
        """True while a check runs in the background: its verdict comes with the next problem()."""
        return any(t is not None and t.is_alive() for t in (getattr(self, "probe", None),
                                                             getattr(self, "reader", None)))


class ClaudeCLI(_Background):
    """The user's Claude subscription, through Claude Code: its own sign-in, or a long-lived token from the
    keychain (keychain_token). A call refused on the sign-in or token is remembered (auth_failed: when, and what
    it used) until a call works or the token changes: `claude auth status` cannot tell (it reports any token as
    signed in, and a lapsed sign-in as signed in too, 2026-11-20). While refused, and for a token now and then, a
    short call checks it, in the background; so do `claude auth status` and the keychain (_Background)."""

    name = "claude"
    web = True         # can search the web (the background check of an answer, the notes)
    vision = True      # reads the screen frames
    TOKEN_SECS = 60            # the keychain is read again this often (a token pasted or removed meanwhile)
    KEYCHAIN_BACKOFF = (30, 120, 600)  # a keychain that does not answer is asked again after these, one after
                                       # the other (a locked one may prompt the user)
    KEYCHAIN_TRIES = 3         # never answered after this many: taken as holding no token (Claude Code's own
                               # sign-in is judged), or as locked when a token was saved (token_mark)
    RETRY_SECS = (60, 300, 1800)   # a refused sign-in or token is tried again after these, one after the other
                               # (from the first again once a call works, a token is saved or a meeting starts)
    TOKEN_CHECK_SECS = 3600    # a token that works is tried this often
    STATUS_SECS = 20           # `claude auth status` is asked again this late at the soonest
    PROBE_SECS = 20

    def __init__(self, path, token=None):
        self.path = path
        self.fixed = token                 # a token typed in Settings and not saved yet (its Test button)
        self.token, self.token_read = (token or ""), (float("inf") if token else 0.0)
        self.keychain_answered = token is not None   # until it has, a refusal says nothing of the sign-in
        self.keychain_misses = 0           # reads in a row it did not answer
        self.retries = 0                   # short calls in a row refused (RETRY_SECS)
        self.auth_failed = None            # (when, "signed_out" or "token_rejected")
        self.probed = {}                   # token -> when it was last tried (a call that worked counts)
        self.probe = None                  # the thread checking now: a short call, or `claude auth status`
        self.reader = None                 # the thread reading the keychain now
        self.read_once = token is not None  # the keychain was asked once (answered or not)
        self.logged_in = None              # what `claude auth status` said last (None: not asked yet)
        self.status_at = 0.0               # ... when it was asked
        self._lock = threading.Lock()

    def env(self, wait="first"):
        """The environment for Claude Code: with the keychain's token when there is one (in place of any the
        engine inherited; without one, an inherited token is left to Claude Code). The keychain is read in the
        background (a locked one takes 5 s to say nothing) and the token last read is used; `wait`: "first" waits
        for the very first read only (a call then goes with the token saved), True for any read under way, False
        for none (the main loop)."""
        return self._env(wait)[0]

    def _env(self, wait="first"):
        """env(), and the keychain's token it holds ("" for none): what a verdict on the call is about."""
        if self.fixed is None and time.time() - self.token_read >= self.TOKEN_SECS:
            self._start(self._read_keychain, before=self._reading, slot="reader")
        reader = self.reader
        if reader is not None and (wait is True or (wait == "first" and not self.read_once)):
            reader.join()
        token = self.token
        env = dict(os.environ)
        if token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        return env, token

    def _reading(self):
        self.token_read = time.time()      # under way: not started again meanwhile

    def _read_keychain(self):
        token = keychain_token()
        if token is None:                  # no answer: keep what was read, ask again later, and later still
            self.keychain_misses += 1
            later = self.KEYCHAIN_BACKOFF[min(self.keychain_misses, len(self.KEYCHAIN_BACKOFF)) - 1]
            self.token_read = time.time() - self.TOKEN_SECS + later
            if self.keychain_misses >= self.KEYCHAIN_TRIES:
                self.keychain_answered = True             # as if it held none: a lapsed sign-in shows again
        else:
            if token != self.token:
                self.token, self.auth_failed = token, None    # a new token, or none: judged afresh
                self.retries = 0
            if bool(token) != token_mark().exists():
                _mark(bool(token))         # saved or removed some other way (Keychain Access, an older version)
            self.keychain_misses = 0
            self.token_read, self.keychain_answered = time.time(), True
        self.read_once = True

    def unsure(self):
        """The keychain has not given what it holds yet: a verdict may change once it does (ModelCheck asks again).
        Not after KEYCHAIN_TRIES: then the verdict stands until it answers (read every 10 minutes)."""
        return self.fixed is None and (not self.keychain_answered or 0 < self.keychain_misses < self.KEYCHAIN_TRIES)

    def retry_now(self):
        """A meeting starts: a refusal is tried again at the first pace."""
        self.retries = 0

    def keychain_locked(self):
        """A token was saved, the keychain has not given it after KEYCHAIN_TRIES, and none was read before."""
        return (not self.token and self.fixed is None and self.keychain_misses >= self.KEYCHAIN_TRIES
                and token_mark().exists())

    def _note(self, error_text, token):
        """A failed call's error text: remembered when it says the sign-in or token was refused (by what is still
        in use: a call that began with a token since replaced says nothing of the new one). Without a token while
        the keychain never answered, nothing: there may be a token Claude Code was not given. A token the engine
        inherited (CLAUDE_CODE_OAUTH_TOKEN, none saved) refused is its own: signing in again would not mend it."""
        if not token and not self.keychain_answered:
            return
        if token == self.token and any(e in (error_text or "").lower() for e in AUTH_ERRORS):
            why = ("token_rejected" if token else "env_token_rejected" if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
                   else "signed_out")
            self.auth_failed = (time.time(), why)

    def _ok(self, token):
        """A call that worked: what it used is accepted."""
        if token == self.token:
            self.auth_failed, self.retries = None, 0
            self.probed[token] = time.time()

    def complete(self, prompt, model, images=(), web=False, timeout=180, as_message=False):
        """One reply. `images` are Anthropic image blocks; with them (or as_message) the prompt goes in as a
        message on stdin and the reply is read from the result event, as the notes have always done."""
        tools = WEB_TOOLS if web else []
        env, token = self._env()
        try:
            if images or as_message:
                message = json.dumps({"type": "user", "message": {
                    "role": "user", "content": [*images, {"type": "text", "text": prompt}]}})
                res = subprocess.run(
                    [self.path, "-p", "--model", model, *BASE_ARGS, *tools, "--input-format", "stream-json",
                     "--output-format", "stream-json", "--verbose"],
                    input=message + "\n", capture_output=True, text=True, timeout=timeout, cwd=sandbox(), env=env)
                error = ""
                for line in reversed(res.stdout.splitlines()):
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("type") == "result":
                        if event.get("is_error") or res.returncode != 0:
                            error = str(event.get("result", "")) if event.get("is_error") else ""   # not a reply
                            break
                        self._ok(token)
                        return event.get("result", "")
                self._note(error + "\n" + res.stderr, token)
                raise LLMError((res.stdout + res.stderr)[-300:])
            res = subprocess.run([self.path, "-p", "--model", model, *BASE_ARGS, *tools, "--", prompt],
                                 capture_output=True, text=True, timeout=timeout, cwd=sandbox(), env=env)
        except (subprocess.TimeoutExpired, OSError) as e:
            raise LLMError(repr(e)) from e
        if res.returncode != 0:
            last = (res.stdout.strip().splitlines() or [""])[-1]
            self._note(res.stderr + "\n" + last, token)              # plain output: the error is its last line
            raise LLMError(f"({res.returncode}): {(res.stderr or res.stdout)[-200:]}")
        self._ok(token)
        return res.stdout or ""

    def stream(self, prompt, model):
        import tempfile
        env, token = self._env()
        err = tempfile.TemporaryFile(mode="w+")          # a file, not a pipe: nobody reads it while it streams
        try:
            proc = subprocess.Popen(
                [self.path, "-p", "--model", model, "--output-format", "stream-json", "--include-partial-messages",
                 "--verbose", *BASE_ARGS, "--", prompt],
                stdout=subprocess.PIPE, stderr=err, text=True, cwd=sandbox(), env=env)
        except OSError as e:                             # not there, not runnable: as complete() says it
            err.close()
            raise LLMError(repr(e)) from e
        return _CLIStream(proc, err, lambda text: self._note(text, token), lambda: self._ok(token))

    def problem(self, wait=False):
        """None when it can run, else "missing", "signed_out" (Claude Code's sign-in), "token_rejected" (the
        token from Settings is not accepted), "env_token_rejected" (the one the engine inherited is not) or
        "keychain_locked" (a token is saved, the keychain does not give it, and calls without it are refused). A
        refusal stays until a call works; it is tried again after RETRY_SECS, and a token that works every
        TOKEN_CHECK_SECS, by a short call; without either, `claude auth status` is asked. All in the background:
        the verdict known now is returned, a check that ended since gives its own (`wait`: for the keychain and the
        check, as the Settings test does)."""
        if not self.path or not Path(self.path).exists():
            return "missing"
        env, token = self._env(wait=bool(wait))           # what the check would use (the reader may change it)
        since = time.time() - self.probed.get(token, 0.0)
        failed = self.auth_failed          # read once each time: a check's thread may clear it meanwhile
        if failed or token:
            retry = self.RETRY_SECS[min(self.retries, len(self.RETRY_SECS) - 1)]
            if since >= (retry if failed else self.TOKEN_CHECK_SECS):
                self._try(env, token, wait)
            failed = self.auth_failed      # the verdict: of the check waited for, or of one that ended before
            if failed and self.keychain_locked():
                return "keychain_locked"   # refused without the token saved: the keychain is to blame
            return failed[1] if failed else None
        if not self.keychain_answered:     # a token may be saved: Claude Code's own sign-in may not matter
            return None

        def status():                      # Claude Code's own word on its sign-in
            try:
                res = subprocess.run([self.path, "auth", "status"], capture_output=True, text=True, timeout=20,
                                     env=env)
                self.logged_in = bool(json.loads(res.stdout).get("loggedIn"))
            except (subprocess.TimeoutExpired, OSError, ValueError, AttributeError):
                self.logged_in = False

        if wait or time.time() - self.status_at >= self.STATUS_SECS:
            self._start(status, wait, before=lambda: setattr(self, "status_at", time.time()))
        return "signed_out" if self.logged_in is False else None

    def _try(self, env, token, wait):
        """A short call with what is in use; its answer goes to _ok or _note (no answer, an overloaded service:
        neither)."""
        def run():
            try:
                res = subprocess.run([self.path, "-p", "--model", "haiku", *BASE_ARGS, "--", "Reply with: ok"],
                                     capture_output=True, text=True, timeout=self.PROBE_SECS, cwd=sandbox(),
                                     env=env)
            except (subprocess.TimeoutExpired, OSError):
                return
            if res.returncode == 0:
                self._ok(token)
            else:
                before = self.auth_failed
                self._note(res.stderr + "\n" + (res.stdout.strip().splitlines() or [""])[-1], token)
                if token == self.token and self.auth_failed not in (None, before):
                    self.retries += 1      # refused again (not busy, not a token since replaced): try later

        self._start(run, wait, before=lambda: self.probed.__setitem__(token, time.time()))


class _CLIStream:
    """Claude Code's streamed reply: the text as it is written. close() stops it (safe from another thread). At
    its end a failed run's error text (stderr) goes to `failed`, a run that worked calls `worked`."""

    def __init__(self, proc, err=None, failed=None, worked=None):
        self.proc, self.err, self.failed, self.worked = proc, err, failed, worked
        self.refused = False               # a result marked as an error came: the end does not say "worked"

    def __iter__(self):
        lines = iter(self.proc.stdout)
        while True:
            try:
                raw = next(lines)
            except (StopIteration, ValueError, OSError):      # the end, or closed under the reader (the watchdog)
                self._ended()
                return
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if event.get("type") == "result" and event.get("is_error") and self.failed:
                self.refused = True
                self.failed(str(event.get("result", "")))
            delta = event.get("event", {}).get("delta", {}) if event.get("type") == "stream_event" else {}
            if delta.get("type") == "text_delta":
                yield delta["text"]

    def _ended(self):
        err, self.err = self.err, None     # taken once: close() from the watchdog thread may race this
        if err is None:
            return
        try:
            code = self.proc.wait(timeout=5)
            if code == 0:
                if self.worked and not self.refused:
                    self.worked()
            elif code > 0 and self.failed:                 # killed (close(), the watchdog): no verdict
                err.seek(0)
                self.failed(err.read()[-2000:])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        finally:
            try:
                err.close()
            except OSError:
                pass

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        self.proc.stdout.close()
        err, self.err = self.err, None
        if err is not None:
            try:
                err.close()
            except OSError:
                pass


class OpenAICompatible(_Background):
    """Any service that speaks the OpenAI chat-completions format."""

    name = "openai"
    web = False        # the format has no web search of its own: answers are not checked online
    FAILING_AFTER = 2  # calls failed in a row before it is shown as a problem (one slow reply is not one)
    FAILING_SECS = 900 # ... and how long after the last failed call: no call is made outside a meeting, so the
                       # problem would otherwise stand until the next one, mended or not
    PROBE_SECS = 20    # a refused key is asked about again this late at the soonest

    def __init__(self, base_url, key="", vision=False, model="?"):
        self.base_url = (base_url or "").rstrip("/")
        self.key = key
        self.model = model         # only to say so when none is set
        self.vision = vision       # the user says whether their model reads images
        self.rejected = False      # the service refused the key (401) on the last call
        self.failures = 0          # calls failed in a row, for any reason
        self.failed_at = 0.0
        self.last_error = ""
        self.probed = False        # the service was asked once whether it takes the key (problem())
        self.probed_at = 0.0
        self.probe = None          # the thread asking it now
        self._lock = threading.Lock()

    def _messages(self, prompt, images):
        content = prompt
        if images and self.vision:
            content = [{"type": "image_url", "image_url": {
                "url": f"data:{b['source']['media_type']};base64,{b['source']['data']}"}} for b in images]
            content.append({"type": "text", "text": prompt})
        return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}]

    def _headers(self):
        # Named: some services turn the standard library's own name away (403) before they look at the key.
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        return headers

    def _failed(self, detail, code=None):
        self.rejected = code == 401            # 403 is also a region or a model the key may not use: not "the key"
        self.failures += 1
        self.failed_at = time.time()
        self.last_error = detail
        return LLMError(detail)

    def _open(self, model, prompt, images, stream, timeout):
        if not self.base_url:
            raise LLMError("no address: set [llm] base_url")
        body = json.dumps({"model": model, "messages": self._messages(prompt, images), "stream": stream}).encode()
        try:
            request = urllib.request.Request(self.base_url + "/chat/completions", data=body, headers=self._headers())
            response = urllib.request.urlopen(request, timeout=timeout)       # noqa: S310 - the user's own address
        except urllib.error.HTTPError as e:
            detail = e.read(300).decode("utf-8", "replace")
            e.close()
            raise self._failed(f"({e.code}): {detail}", e.code) from e
        except (OSError, ValueError, http.client.HTTPException) as e:        # refused, timed out, bad address
            raise self._failed(repr(e)) from e
        self.rejected, self.failures = False, 0
        return response

    def complete(self, prompt, model, images=(), web=False, timeout=180, as_message=False):
        with self._open(model, prompt, images, False, timeout) as response:
            try:
                reply = json.loads(response.read())
                return reply["choices"][0]["message"]["content"] or ""
            except (OSError, ValueError, KeyError, IndexError, TypeError, http.client.HTTPException) as e:
                raise self._failed(f"unreadable reply: {e!r}") from e

    def stream(self, prompt, model):
        return _SSEStream(self._open(model, prompt, (), True, 60))

    def _probe(self):
        """The service's answer to "which models are there?" with this key: its status code (200, 401...), or None
        when it could not be asked. Free, and most services have it; one that has not (404) says nothing."""
        try:
            request = urllib.request.Request(self.base_url + "/models", headers=self._headers())
            with urllib.request.urlopen(request, timeout=10) as response:     # noqa: S310 - the user's own address
                return response.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code
        except (OSError, ValueError, http.client.HTTPException):
            return None

    def problem(self, wait=False):
        """None when it can run, else "no_url", "no_model", "rejected" (the key was refused) or "failing" (calls
        kept failing a moment ago: last_error says how; a wrong model name, a service that is down). The first
        time, and while the key is refused, the service is asked whether it takes the key, in the background (up
        to 10 s, more for a name that does not resolve; `wait`: for it): so a wrong key shows before the first
        meeting, and clears once it is mended although no meeting is on."""
        if not self.base_url:
            return "no_url"
        if not self.model:
            return "no_model"
        if not self.probed or (self.rejected and (wait or time.time() - self.probed_at >= self.PROBE_SECS)):

            def ask():
                code = self._probe()
                if code in (200, 401):
                    self.rejected = code == 401

            def started():
                self.probed, self.probed_at = True, time.time()

            self._start(ask, wait, before=started)
        if self.rejected:
            return "rejected"
        recent = time.time() - self.failed_at < self.FAILING_SECS
        return "failing" if self.failures >= self.FAILING_AFTER and recent else None


class _SSEStream:
    """A streamed chat completion: the text as it is written. A model's reasoning, sent apart from the reply, is
    left out. close() stops it, from another thread too: the connection is shut, so a read that waits on a
    stalled service ends at once (closing the reply alone waits for that read)."""

    def __init__(self, response):
        self.response = response

    def __iter__(self):
        try:
            for raw in self.response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    choices = json.loads(data).get("choices") or [{}]
                    text = (choices[0].get("delta") or {}).get("content")
                except (ValueError, AttributeError, IndexError):
                    continue
                if text:
                    yield text
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            return                                 # closed under the reader, or the connection dropped

    def close(self):
        try:
            sock = getattr(getattr(getattr(self.response, "fp", None), "raw", None), "_sock", None)
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError, AttributeError):
            pass
        try:
            self.response.close()
        except (OSError, ValueError, AttributeError):
            pass


class NoProvider:
    """[llm] provider names neither kind: nothing is sent anywhere (not to Claude either: the user who wrote
    "ollama" expects the meeting to stay on the Mac)."""

    name = "none"
    web = vision = False

    def complete(self, *args, **kw):
        raise LLMError('[llm] provider must be "claude" or "openai"')

    stream = complete

    def problem(self, wait=False):
        return "unknown_provider"

    def checking(self):
        return False

    def unsure(self):
        return False

    def retry_now(self):
        pass


def api_key(section):
    """The service's key: the environment's, else the first line of [llm] api_key_file. "" when there is none
    (a model on this Mac needs none)."""
    if os.environ.get(KEY_ENV):
        return os.environ[KEY_ENV].strip()
    try:           # read leniently: a key file in another encoding must not stop the whole program at its start
        path = Path(os.path.expanduser(section.get("api_key_file") or DEFAULT_KEY_FILE))
        return path.read_text(encoding="utf-8", errors="replace").split("\n")[0].strip().lstrip("\ufeff")
    except (OSError, ValueError):
        return ""


def from_config(cfg, claude_path):
    """(provider, models) for this config. models: the model's name for each job: "notes" (the periodic notes),
    "check" (do the new lines hold a question?), "answer" (the instant answer), "verify" (its check online),
    "screen" (who is speaking, read from a frame)."""
    section = cfg.get("llm", {})
    explain, copilot, screen = cfg.get("explain", {}), cfg.get("copilot", {}), cfg.get("screen", {})
    provider = str(section.get("provider", "claude")).strip().lower()
    if provider not in ("claude", "openai"):
        return NoProvider(), dict.fromkeys(("notes", "check", "answer", "verify", "screen"), "")
    if provider == "openai":
        model = section.get("model", "")
        models = {job: model for job in ("notes", "answer", "verify", "screen")}
        models["check"] = section.get("fast_model") or model
        return OpenAICompatible(section.get("base_url", ""), api_key(section), bool(section.get("vision", False)),
                                model), models
    notes = copilot.get("model", "claude-sonnet-5-5")
    return ClaudeCLI(claude_path), {
        "notes": notes, "check": explain.get("model", "claude-haiku-5-5"),
        "answer": explain.get("answer_model", "claude-sonnet-5-5"), "verify": explain.get("verify_model", notes),
        "screen": screen.get("speaker_model", "claude-sonnet-5-5")}
