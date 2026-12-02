import Java from "frida-java-bridge";

type MusicMetadata = {
  bookId: string;
  title: string | null;
  artist: string | null;
  albumId: string | null;
  albumTitle: string | null;
  version: string | null;
  authorId: string | null;
};

const observedBookIds: Record<string, boolean> = {};

function optionalText(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  const text = String(value).trim();
  return text.length > 0 ? text : null;
}

function normalizeText(value: string): string {
  return value.toLowerCase().replace(/\s+/g, "");
}

function splitArtists(artist?: string): string[] {
  if (!artist) return [];
  return artist
    .split(/[/&、，,;]+/)
    .map((part) => normalizeText(part.trim()))
    .filter((part) => part.length > 0);
}

function extractAuthorId(item: Java.Wrapper): string | null {
  try {
    const listVal = item.authorInfos.value;
    if (!listVal) return null;
    const listCls = Java.use("java.util.List");
    if (!listCls.class.isInstance(listVal)) return null;
    const listObj = Java.cast(listVal, listCls);
    if (Number(listObj.size()) <= 0) return null;
    const first = listObj.get(0);
    if (!first) return null;
    const authorCls = Java.use("com.xs.fm.rpc.model.AuthorInfo");
    const authorObj = Java.cast(first as Java.Wrapper, authorCls);
    const val = optionalText(authorObj.authorId.value);
    return val && /^\d{10,24}$/.test(val) ? val : null;
  } catch (_error) {
    return null;
  }
}

Java.perform(function () {
  const ByteArrayOutputStream = Java.use("java.io.ByteArrayOutputStream");
  const Request = Java.use("com.bytedance.retrofit2.client.Request");
  Request.$init.overloads.forEach(function (overload) {
    overload.implementation = function () {
      const result = overload.apply(this, Array.from(arguments));
      const url = String(this.getUrl());
      const match = /\/comment\/check\/(\d{16,20})\/v1\//.exec(url);
      if (match && !observedBookIds[match[1]]) {
        observedBookIds[match[1]] = true;
        send({type: "book_id", value: match[1]});
      }
      if (url.indexOf("/playerapi/video_model/mget/") >= 0) {
        try {
          const body = this.getBody();
          if (body) {
            const stream = ByteArrayOutputStream.$new();
            body.writeTo(stream);
            const parsed = JSON.parse(String(stream.toString()));
            [parsed.book_id].concat(parsed.item_ids || []).forEach(function (value: unknown) {
              const bookId = String(value || "");
              if (/^\d{16,20}$/.test(bookId) && !observedBookIds[bookId]) {
                observedBookIds[bookId] = true;
                send({type: "book_id", value: bookId});
              }
            });
          }
        } catch (error) {
          send({type: "hook_error", stage: "video-model-body", detail: String(error)});
        }
      }
      return result;
    };
  });
});

rpc.exports = {
  clearseen() {
    Object.keys(observedBookIds).forEach((key) => delete observedBookIds[key]);
    return "ok";
  },
  settext(value: string) {
    return new Promise<string>((resolve) => Java.perform(function () {
      const visible: Java.Wrapper[] = [];
      Java.choose("android.widget.EditText", {
        onMatch(editText) { if (editText.isShown()) visible.push(editText); },
        onComplete() {
          if (visible.length === 0) { resolve("no-visible-edittext"); return; }
          Java.scheduleOnMainThread(function () {
            try {
              const editText = visible[0];
              editText.requestFocus();
              const text = Java.use("java.lang.String").$new(value);
              const bufferType = Java.use("android.widget.TextView$BufferType");
              editText.setText(text, bufferType.EDITABLE.value);
              editText.setSelection(editText.length());
              resolve("ok");
            } catch (error) { resolve("set-text-error:" + error); }
          });
        },
      });
    }));
  },
  findsong(title: string, artist?: string) {
    const normalizedTitle = normalizeText(title);
    const artistTokens = splitArtists(artist);
    return new Promise<string>((resolve) => Java.perform(function () {
      type TextEntry = {
        text: string;
        norm: string;
        left: number;
        top: number;
        right: number;
        bottom: number;
        cx: number;
        cy: number;
      };
      const rawViews: TextEntry[] = [];
      let maxBottom = 0;
      Java.choose("android.widget.TextView", {
        onMatch(textView) {
          try {
            if (!textView.isShown()) return;
            const clsName = String(textView.getClass().getName() || "");
            if (clsName.indexOf("EditText") >= 0) return;
            const width = Number(textView.getWidth());
            const height = Number(textView.getHeight());
            if (!(width > 0 && height > 0)) return;
            const location = Java.array("int", [0, 0]);
            textView.getLocationOnScreen(location);
            const left = Number(location[0]);
            const top = Number(location[1]);
            if (top < 160) return;
            const text = String(textView.getText() || "").trim();
            if (!text) return;
            const right = left + width;
            const bottom = top + height;
            if (bottom > maxBottom) maxBottom = bottom;
            rawViews.push({
              text,
              norm: normalizeText(text),
              left,
              top,
              right,
              bottom,
              cx: left + Math.floor(width / 2),
              cy: top + Math.floor(height / 2),
            });
          } catch (_error) {}
        },
        onComplete() {
          const views = rawViews.filter(
            (v) => !(maxBottom >= 1000 && v.top > maxBottom - 140 && v.text.indexOf("·") >= 0)
          );
          const titleCandidates = views.filter((v) => v.norm === normalizedTitle);
          if (titleCandidates.length === 0) {
            const joined = views.map((v) => v.text).join(" ");
            if (
              joined.indexOf("安全验证") >= 0 ||
              joined.indexOf("请完成验证") >= 0 ||
              ((joined.indexOf("滑块") >= 0 || joined.indexOf("拼图") >= 0) &&
                joined.indexOf("验证") >= 0)
            ) {
              resolve("search-verification-required");
              return;
            }
            if (
              joined.indexOf("网络出错") >= 0 ||
              joined.indexOf("请确认网络") >= 0 ||
              joined.indexOf("网络异常") >= 0 ||
              joined.indexOf("网络连接失败") >= 0 ||
              joined.indexOf("加载失败") >= 0
            ) {
              resolve("search-network-error");
              return;
            }
            resolve("no-exact-title");
            return;
          }
          const ranked = titleCandidates.map((cand) => {
            const nearby = views.filter(
              (other) =>
                other !== cand &&
                other.top >= cand.top - 40 &&
                other.top <= cand.bottom + 160 &&
                other.left >= cand.left - 120 &&
                other.left <= cand.right + 500
            );
            const artistMatch =
              artistTokens.length > 0 &&
              nearby.some((o) => artistTokens.some((tok) => o.norm.indexOf(tok) >= 0));
            const nonMusic = nearby.some(
              (o) =>
                o.text === "阅读" ||
                o.text === "完结" ||
                o.text === "连载" ||
                o.text.indexOf("人在读") >= 0 ||
                o.text.indexOf("潜力好书") >= 0 ||
                /^\d+\.\d+分$/.test(o.text)
            );
            const musicMeta = nearby.some(
              (o) => o.text.indexOf("热度") >= 0 || o.text.indexOf("·") >= 0
            );
            return { cand, artistMatch, nonMusic, musicMeta };
          });
          ranked.sort((a, b) => {
            const nm = (a.nonMusic ? 1 : 0) - (b.nonMusic ? 1 : 0);
            if (nm !== 0) return nm;
            const am = (a.artistMatch ? 0 : 1) - (b.artistMatch ? 0 : 1);
            if (am !== 0) return am;
            const mm = (a.musicMeta ? 0 : 1) - (b.musicMeta ? 0 : 1);
            if (mm !== 0) return mm;
            return a.cand.top - b.cand.top;
          });
          const best = ranked[0];
          if (best.nonMusic && !best.artistMatch) {
            resolve("no-exact-title");
            return;
          }
          resolve(`${best.cand.cx},${best.cand.cy}`);
        },
      });
    }));
  },
  currentbook(title: string, artist?: string) {
    const normalizedTitle = normalizeText(title);
    const artistTokens = splitArtists(artist);
    return new Promise<string>((resolve) => Java.perform(function () {
      const matches: { musicId: string; authorNorm: string }[] = [];
      Java.choose("com.dragon.read.music.player.redux.MusicItem", {
        onMatch(item) {
          try {
            const songName = String(item.songName.value || "");
            const musicId = String(item.musicId.value || "");
            if (normalizeText(songName) === normalizedTitle && /^\d{16,20}$/.test(musicId)) {
              let authorNorm = "";
              try {
                authorNorm = normalizeText(optionalText(item.authorName.value) || "");
              } catch (_error) {}
              matches.push({ musicId, authorNorm });
            }
          } catch (_error) {}
        },
        onComplete() {
          if (matches.length === 0) {
            resolve("no-exact-current-song");
            return;
          }
          if (artistTokens.length > 0) {
            const artistMatch = matches.find((m) =>
              artistTokens.some((tok) => m.authorNorm.indexOf(tok) >= 0)
            );
            if (artistMatch) {
              resolve(artistMatch.musicId);
              return;
            }
          }
          resolve(matches[0].musicId);
        },
      });
    }));
  },
  currentmetadata(bookId: string) {
    return new Promise<MusicMetadata | string>((resolve) => Java.perform(function () {
      let resolved = false;
      Java.choose("com.dragon.read.music.player.redux.MusicItem", {
        onMatch(item) {
          if (resolved) return;
          try {
            const musicId = String(item.musicId.value || "");
            if (musicId !== bookId) return;
            let albumId: string | null = null;
            let albumTitle: string | null = null;
            let extraVersion: string | null = null;
            try {
              const extra = item.musicExtraInfo.value;
              if (extra) {
                albumId = optionalText(extra.musicAlbumID.value);
                albumTitle = optionalText(extra.albumTitle.value);
                extraVersion = optionalText(extra.singingVersion.value);
              }
            } catch (_error) {}
            resolved = true;
            resolve({
              bookId: musicId,
              title: optionalText(item.songName.value),
              artist: optionalText(item.authorName.value),
              albumId,
              albumTitle,
              version: optionalText(item.singingVersion.value) || extraVersion,
              authorId: extractAuthorId(item),
            });
          } catch (_error) {}
        },
        onComplete() { if (!resolved) resolve("no-exact-current-song"); },
      });
    }));
  },
};
