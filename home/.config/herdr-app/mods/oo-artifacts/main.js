// Artifacts: reports and notes an agent left for you, written by `herdr-artifact`.
// One list per folder in <root>/artifacts, where the root is named by
// ~/.config/ooodnakov/herdr-data (or ~/.local/share/ooodnakov/herdr before that);
// click one to read its latest version, ← goes back. The detail copies the
// version's path and deletes it through the command's compare-and-set (the
// command itself remotely); the panel itself only reads.
import { View, div } from "gpui-kit";
import { v_flex, h_flex, TextView } from "gpui-base";
import { spaces, panes, focused, exec, readTextFile, writeTextFile, watchFolder, theme, home, checking } from "herdr";

const POINTER = `${home()}/.config/ooodnakov/herdr-data`;
const DEFAULT_ROOT = `${home()}/.local/share/ooodnakov/herdr`;
const REMOTE_ROOT = 'if [ -r "$HOME/.config/ooodnakov/herdr-data" ]; then cat "$HOME/.config/ooodnakov/herdr-data"; else printf "%s" "${XDG_DATA_HOME:-$HOME/.local/share}/ooodnakov/herdr"; fi';
const ROOTS = new Map();
const PROBES = new Map();
// The folder→slug index changes only when a new folder starts a list, so one
// read serves every poll: concurrent readers share the in-flight text and a
// resolved one is reused for four seconds.
const INDEXES = new Map();
const INDEX_TTL = 4000;
const norm = (path) => String(path).replace(/\\/g, "/").replace(/\/+$/, "");
const pointed = (text) => norm(String(text ?? "").trim());
const textOf = (data) => `${JSON.stringify(data, null, 2)}\n`;

function safeRelPath(rel) {
  if (typeof rel !== "string" || !rel || rel.includes("\0")) return null;
  if (rel.startsWith("/") || rel.startsWith("\\")) return null;
  const normalized = rel.replace(/\\/g, "/");
  const parts = normalized.split("/");
  if (parts.some((part) => !part || part === "." || part === "..")) return null;
  if (parts[0].includes(":")) return null;
  return normalized;
}

function safeSlug(slug) {
  const safe = safeRelPath(slug);
  return safe && !safe.includes("/") ? safe : null;
}

// Each machine keeps its own lists; a space on another machine reads them there.
// The command records the root in `herdr-data`; the mod only reads that file.
async function rootFor(on) {
  if (!on) {
    const text = await readTextFile(POINTER).catch(() => null);
    return pointed(text) || DEFAULT_ROOT;
  }
  if (!ROOTS.has(on)) {
    const probe = await exec("sh", ["-c", REMOTE_ROOT], { on }).catch(() => null);
    ROOTS.set(on, probe?.code === 0 ? pointed(probe.stdout) || null : null);
  }
  return ROOTS.get(on);
}

// One index.json read per cache window, shared by concurrent readers; a failed
// read is not cached, so the next poll retries it.
function indexText(root, on) {
  const key = `${on ?? ""}|${root}`;
  const cached = INDEXES.get(key);
  if (cached && Date.now() - cached.at < INDEX_TTL) return cached.promise;
  const entry = { at: Date.now(), promise: null };
  entry.promise = readTextFile(`${root}/index.json`, { on }).then(
    (text) => {
      entry.at = Date.now();
      return text;
    },
    (error) => {
      if (INDEXES.get(key) === entry) INDEXES.delete(key);
      throw error;
    },
  );
  INDEXES.set(key, entry);
  return entry.promise;
}

function here() {
  const space = spaces().find((s) => s.active);
  const f = focused();
  const pane = f?.pane ? panes().find((p) => p.pane === f.pane) : null;
  return { folder: pane?.cwd || f?.cwd || space?.folder, on: space?.machine ?? null };
}

// A remote machine needs the command and its store before the list means anything;
// one shell per machine answers both, and the local path never probes.
async function probeFor(on) {
  if (!on) return "ok";
  if (!PROBES.has(on)) {
    const result = await exec("sh", ["-c", '(command -v herdr-task >/dev/null 2>&1 || [ -x "$HOME/.local/bin/herdr-task" ]) && ls -d "$HOME/.local/share/ooodnakov/herdr" >/dev/null'], { on }).catch(() => null);
    if (!result) return "unknown";
    // `command -v` fails silently; a missing store fails in `ls`, which writes to stderr.
    PROBES.set(on, result.code === 0 ? "ok" : String(result.stderr ?? "").trim() ? "store" : "task");
  }
  return PROBES.get(on);
}

function age(iso) {
  const then = Date.parse(iso || "");
  if (!then) return "";
  const minutes = Math.max(0, Math.round((Date.now() - then) / 60000));
  if (minutes < 60) return `${minutes}m`;
  if (minutes < 60 * 24) return `${Math.round(minutes / 60)}h`;
  return `${Math.round(minutes / (60 * 24))}d`;
}

function chip(label, action, t, danger = false) {
  return h_flex().h(22).px(8).rounded(6).flex_none().cursor_pointer().text_size(11).bg(t.chrome)
    .text_color(danger ? t.blocked : t.muted)
    .hover((s) => s.bg(t.hover).text_color(danger ? t.blocked : t.foreground))
    .on_click(action).child(label);
}

export default class Artifacts extends View {
  init(_props, cx) {
    this.bare = Boolean(_props?.bare);
    this.focus = null;
    this.folder = null;
    this.data = null;
    this.selected = null;
    this.content = null;
    this.error = null;
    this.loading = false;
    this.token = null;
    this.watch = null;
    this.timer = null;
    // One read at a time: a poll never stacks another remote exec on a read still running.
    this.reading = false;
    // The raw list text last read, so an idle remote poll can tell nothing changed.
    this.listText = null;
    this.pollDelay = 5000;
    this.confirm = null;
    this.copied = null;
    if (checking()) return;
  }

  // Follow the data folder; herdr's watch is local-only, so a remote space and a
  // rejected watch (missing folder, oversized tree) fall back to the timer.
  follow(cx) {
    const token = `${this.on ?? ""}|${this.root}`;
    if (this.token === token) return;
    this.stop();
    this.token = token;
    if (checking() || !this.root) return;
    if (this.on) {
      this.poll(cx);
      return;
    }
    cx.spawn(async (cx) => {
      try {
        while (this.token === token) {
          const watch = watchFolder(this.root);
          this.watch = watch;
          await watch;
          if (this.token !== token) return;
          this.watch = null;
          if (!this.folder || !this.focus) continue;
          await this.read(this.focus, cx);
          if (this.token === token) cx.notify();
        }
      } catch {
        if (this.token !== token) return;
        this.watch = null;
        this.poll(cx);
      }
    });
  }

  stop() {
    this.watch?.cancel();
    this.watch = null;
    this.timer?.cancel();
    this.timer = null;
  }

  // A remote read wakes another machine, so a quiet list polls slower: the
  // delay doubles while the list text does not change, up to 30s, and snaps
  // back to 5s on any change. `after` is re-armed only once a read settles,
  // so ticks never overlap.
  poll(cx) {
    if (this.timer) return;
    this.pollDelay = 5000;
    this.arm(cx);
  }

  arm(cx) {
    const token = this.token;
    this.timer = cx.timer.after(this.pollDelay, (cx) => {
      this.timer = null;
      if (this.token !== token) return;
      const before = this.listText;
      this.reload(cx, (cx) => {
        if (this.token !== token) return;
        this.pollDelay = this.listText === before ? Math.min(this.pollDelay * 2, 30000) : 5000;
        this.arm(cx);
      });
    });
  }

  ensure(cx) {
    const at = here();
    const key = `${at.folder}|${at.on ?? ""}`;
    if (key === this.focus) return;
    this.focus = key;
    this.stop();
    this.token = null;
    this.folder = null;
    this.root = null;
    this.on = at.on ?? null;
    this.data = null;
    this.listText = null;
    this.selected = null;
    this.content = null;
    this.error = null;
    this.missing = null;
    this.confirm = null;
    this.copied = null;
    if (!at.folder) {
      this.error = "No folder";
      return;
    }
    this.loading = true;
    cx.spawn(async (cx) => {
      const root = await rootFor(at.on);
      if (!root) {
        if (this.focus === key) { this.error = `Cannot find this machine's home (${at.on})`; this.loading = false; }
        cx.notify();
        return;
      }
      const [probe, top] = await Promise.all([
        probeFor(at.on),
        exec("git", ["rev-parse", "--show-toplevel"], { cwd: at.folder, on: at.on }).catch(() => null),
      ]);
      const folder = norm(top?.code === 0 && top.stdout.trim() ? top.stdout.trim() : at.folder);
      if (this.focus !== key) return;
      this.root = root;
      this.folder = folder;
      this.missing = probe === "task" ? `herdr-task missing on ${at.on}` : probe === "store" ? "no store yet" : null;
      await this.read(key, cx);
      this.loading = false;
      if (this.focus === key) this.follow(cx);
      cx.notify();
    });
  }

  // `done` runs once the read settles, so the remote poll re-arms only then.
  reload(cx, done) {
    if (!this.folder) {
      this.focus = null;
      cx.notify();
      done?.(cx);
      return;
    }
    // A read still running will refresh the panel; starting another would only
    // stack remote execs on top of it.
    if (this.reading) {
      done?.(cx);
      return;
    }
    cx.spawn(async (cx) => {
      await this.read(this.focus, cx);
      cx.notify();
      done?.(cx);
    });
  }

  async read(key, cx) {
    // Without the command or its store the list would only look empty, so the panel says why.
    if (this.missing) return;
    this.reading = true;
    try {
      const on = this.on;
      const index = JSON.parse((await indexText(this.root, on)) || "{}");
      const rawSlug = index?.folders?.[this.folder];
      const slug = rawSlug ? safeSlug(rawSlug) : null;
      if (rawSlug && !slug) throw new Error(`Unsafe artifact slug: ${rawSlug}`);
      const text = slug ? await readTextFile(`${this.root}/artifacts/${slug}.json`, { on }) : null;
      if (this.focus !== key) return;
      this.slug = slug ?? null;
      this.listText = text ?? null;
      this.data = text ? JSON.parse(text) : { artifacts: [] };
      this.error = null;
    } catch (error) {
      if (this.focus === key) this.error = String(error);
    } finally {
      this.reading = false;
    }
  }

  latest(artifact) {
    return artifact.versions?.[artifact.versions.length - 1] ?? null;
  }

  open(artifact, cx) {
    const version = this.latest(artifact);
    this.selected = artifact.id;
    this.content = null;
    if (!version) return;
    const relPath = safeRelPath(version.path);
    if (!relPath) {
      this.content = "(unsafe version path)";
      return;
    }
    const key = this.focus;
    cx.spawn(async (cx) => {
      const text = await readTextFile(`${this.root}/${relPath}`, { on: this.on }).catch(() => null);
      if (this.focus !== key || this.selected !== artifact.id) return;
      this.content = text ?? "(cannot read this version)";
      cx.notify();
    });
  }

  // Delete from the panel: the same list the CLI writes, replaced only if nothing
  // else touched it first. On a remote machine the command does it under its own lock.
  async remove(artifact, cx) {
    const slug = safeSlug(this.slug);
    if (!slug) {
      this.error = "Unsafe artifact slug";
      this.confirm = null;
      cx.notify();
      return;
    }
    const path = `${this.root}/artifacts/${slug}.json`;
    try {
      if (this.on) {
        const result = await exec("hc", ["exec", "--on", this.on, "--", "herdr-artifact", "rm", artifact.id, "--folder", this.folder]);
        if (result.code !== 0) throw new Error(result.stderr || `herdr-artifact rm failed (${result.code})`);
      } else {
        const text = await readTextFile(path);
        const data = text ? JSON.parse(text) : { artifacts: [] };
        data.artifacts = (data.artifacts ?? []).filter((item) => item.id !== artifact.id);
        await writeTextFile(path, textOf(data), text);
      }
      this.selected = null;
      this.content = null;
      this.confirm = null;
      this.focus = null;
      this.data = null;
    } catch (error) {
      this.error = String(error);
      this.confirm = null;
    }
    cx.notify();
  }

  rows(artifacts, t) {
    return artifacts.map((artifact) => {
      const version = this.latest(artifact);
      return h_flex().id(`oo-artifact-${artifact.id}`).h(34).flex_none().mx(6).px(6).gap(8).items_center().rounded(7)
        .cursor_pointer().hover((s) => s.bg(t.hover))
        .on_click((_event, cx) => this.open(artifact, cx))
        .child(div().w(7).h(7).flex_none().rounded(4).bg(t.accent))
        .child(div().flex_1().min_w(0).truncate().child(artifact.title ?? ""))
        .child(div().text_size(11).text_color(t.dim).child(`v${version?.n ?? 0}`))
        .child(div().text_size(11).text_color(t.dim).child(age(version?.at)));
    });
  }

  detail(artifact, t, cx) {
    const version = this.latest(artifact);
    const relPath = version ? safeRelPath(version.path) : null;
    const slug = safeSlug(this.slug);
    const path = version
      ? (relPath ? `${this.root}/${relPath}` : null)
      : (slug ? `${this.root}/artifacts/${slug}.json` : null);
    return v_flex().size_full().min_h(0)
      .child(h_flex().h(36).flex_none().px(10).gap(8).items_center().border_b(1).border_color(t.border)
        .child(div().id("oo-artifact-back").w(20).cursor_pointer().text_color(t.muted)
          .on_click((_event, cx) => { this.selected = null; this.content = null; this.confirm = null; cx.notify(); }).child("←"))
        .child(div().flex_1().min_w(0).truncate().font_semibold().child(artifact.title ?? ""))
        .child(div().text_size(11).text_color(t.dim).child(`v${version?.n ?? 0}`)))
      .child(v_flex().flex_1().min_h(0).overflow_y_scrollbar().p(12)
        .when(this.content === null, (el) => el.child(div().text_size(12).text_color(t.dim).child("Loading…")))
        .when(this.content !== null, (el) => el.child(TextView.markdown("oo-artifact-body", this.content).selectable(true))))
      .child(h_flex().h(34).flex_none().px(10).gap(6).items_center().border_t(1).border_color(t.border)
        .child(div().text_size(11).text_color(t.dim).child(`${artifact.id} · v${version?.n ?? 0} · ${age(version?.at)} ago`))
        .when(Boolean(this.error), (row) => row.child(div().text_size(11).text_color(t.muted).child(this.error)))
        .child(div().flex_1())
        .when(this.confirm !== artifact.id, (row) => row
          .child(chip(this.copied === artifact.id ? "Copied" : "Copy path", () => {
            if (!path) return;
            cx.write_to_clipboard(path);
            this.copied = artifact.id;
            cx.notify();
            cx.timer.after(1500, () => { if (this.copied === artifact.id) { this.copied = null; cx.notify(); } });
          }, t))
          .child(chip("Delete", () => { this.confirm = artifact.id; cx.notify(); }, t)))
        .when(this.confirm === artifact.id, (row) => row
          .child(div().text_size(11).text_color(t.dim).child("Delete this artifact?"))
          .child(chip("Delete", () => this.remove(artifact, cx), t, true))
          .child(chip("Cancel", () => { this.confirm = null; cx.notify(); }, t))));
  }

  render(cx) {
    this.ensure(cx);
    const t = theme();
    const artifacts = this.data?.artifacts ?? [];
    const selected = artifacts.find((artifact) => artifact.id === this.selected);
    return v_flex().id("oo-artifacts").size_full().min_h(0).overflow_hidden().text_color(t.foreground).text_size(13)
      .when(!this.bare, (el) => el.rounded(10).bg(t.background).border_1().border_color(t.border))
      .when(!selected, (el) => el
        .child(h_flex().h(42).flex_none().px(14).gap(8).items_center().border_b(1).border_color(t.border)
          .child(div().font_semibold().child("Artifacts"))
          .child(div().flex_1())
          .child(div().text_size(11).text_color(t.dim).child(this.folder?.split("/").pop() ?? "")))
        .child(v_flex().id("oo-artifacts-list").flex_1().min_h(0).overflow_y_scrollbar().py(4)
          .children(this.rows(artifacts, t))
          .when(!artifacts.length && !this.error && !this.missing, (el) => el.child(div().p(12).gap(4).text_size(12).text_color(t.dim)
            .child(this.loading ? "Loading…" : "No artifacts")
            .child(div().text_size(11).child('Agents add them with herdr-artifact add "…" --from report.md'))))
          .when(Boolean(this.missing), (el) => el.child(div().p(12).text_size(12).text_color(t.muted).child(this.missing)))
          .when(Boolean(this.error), (el) => el.child(div().p(12).text_size(12).text_color(t.muted).child(this.error)))))
      .when(Boolean(selected), (el) => el.child(this.detail(selected, t, cx)));
  }
}
