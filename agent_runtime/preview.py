"""文件预览提取(stdlib):图片类型纠正/md·csv/html/pdf/docx/xlsx/pptx。

返回 dict: kind=image|text|table|html|pdf|binary, 附 data_url/text/rows。
解析失败如实 binary+error,不编造内容。
"""
import base64, csv, io, mimetypes, re, zipfile
import xml.etree.ElementTree as ET

IMG_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
           ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
           ".svg": "image/svg+xml", ".avif": "image/avif"}
TEXT_EXT = {".md", ".markdown", ".txt", ".log", ".json", ".py", ".js", ".ts",
            ".css", ".xml", ".yaml", ".yml", ".toml", ".ini", ".sh"}
AUDIO_EXT = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
             ".ogg": "audio/ogg", ".oga": "audio/ogg", ".flac": "audio/flac",
             ".aac": "audio/aac", ".opus": "audio/opus", ".amr": "audio/amr",
             ".wma": "audio/x-ms-wma"}
VIDEO_EXT = {".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
             ".m4v": "video/mp4", ".ogv": "video/ogg", ".mkv": "video/x-matroska",
             ".avi": "video/x-msvideo"}
MAX_TEXT, MAX_ROWS, MAX_COLS = 200000, 200, 30


def _ext(name):
    m = re.search(r"\.[A-Za-z0-9]{1,8}$", (name or "").lower())
    return m.group(0) if m else ""


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _texts(el, names=("t",)):
    return "".join(n.text or "" for n in el.iter() if _local(n.tag) in names)


def _docx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    out = []
    body = next((e for e in root.iter() if _local(e.tag) == "body"), root)
    for el in body:
        ln = _local(el.tag)
        if ln == "p":
            t = _texts(el).strip()
            if t:
                out.append(t)
        elif ln == "tbl":
            rows = []
            for tr in el.iter():
                if _local(tr.tag) == "tr":
                    cells = [_texts(tc).strip() for tc in tr
                             if _local(tc.tag) == "tc"]
                    if cells:
                        rows.append(cells)
            if rows:
                w = max(len(r) for r in rows)
                rows = [r + [""] * (w - len(r)) for r in rows]
                tbl = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * w]
                tbl += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                out.append("\n".join(tbl))
    return "\n\n".join(out)


def _xlsx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            shared = [_texts(si) for si in root if _local(si.tag) == "si"]
        sheets = sorted(n for n in names
                        if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        if not sheets:
            raise ValueError("xlsx 无工作表")
        root = ET.fromstring(z.read(sheets[0]))
    rows = []
    for row in root.iter():
        if _local(row.tag) != "row":
            continue
        cells = {}
        for c in row:
            if _local(c.tag) != "c":
                continue
            ref = c.get("r", "")
            col = 0
            for ch in re.match(r"[A-Z]*", ref).group(0):
                col = col * 26 + ord(ch) - 64
            v = next((n.text for n in c if _local(n.tag) == "v"), None)
            if c.get("t") == "s" and v is not None:
                v = shared[int(v)] if int(v) < len(shared) else ""
            elif c.get("t") == "inlineStr":
                v = _texts(c)
            cells[max(col - 1, 0)] = "" if v is None else str(v)
        if cells:
            rows.append([cells.get(i, "") for i in range(min(max(cells) + 1, MAX_COLS))])
        if len(rows) >= MAX_ROWS:
            break
    return rows


def _pptx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        slides = sorted((n for n in z.namelist()
                         if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.search(r"(\d+)", n).group(1)))
        out = []
        for i, n in enumerate(slides, 1):
            root = ET.fromstring(z.read(n))
            paras = [_texts(p).strip() for p in root.iter()
                     if _local(p.tag) == "p"]
            paras = [p for p in paras if p]
            out.append(f"## 第 {i} 页\n\n" + "\n\n".join(paras))
    return "\n\n".join(out)


def extract_preview(meta, data):
    name = (meta.get("name") or "").lower()
    ext = _ext(name)
    ct = (meta.get("content_type") or "").lower().split(";")[0].strip()
    # 图片:扩展名优先纠正 octet-stream 等不可靠类型(截图空白根因)
    img_ct = IMG_EXT.get(ext) or (ct if ct.startswith("image/") else None)
    if img_ct and len(data) <= 8 * 1024 * 1024:
        return {"kind": "image", "content_type": img_ct,
                "data_url": f"data:{img_ct};base64," +
                            base64.b64encode(data).decode()}
    # 音频/视频:扩展名优先纠正类型,给前端 <audio>/<video> 播放器
    media = None
    if ct.startswith("audio/") or (ext in AUDIO_EXT and not ct.startswith("video/")):
        media = ("audio", AUDIO_EXT.get(ext) or ct)
    elif ct.startswith("video/") or ext in VIDEO_EXT:
        media = ("video", VIDEO_EXT.get(ext) or ct)
    if media:
        if len(data) <= 12 * 1024 * 1024:
            return {"kind": media[0], "content_type": media[1],
                    "data_url": f"data:{media[1]};base64," +
                                base64.b64encode(data).decode()}
        return {"kind": "binary", "error": "音视频超过 12MB,请下载查看"}
    if ext in (".zip", ".jar", ".whl") or ct in ("application/zip", "application/x-zip-compressed"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                rows = [["文件", "大小"]] + [[i.filename, str(i.file_size)]
                        for i in z.infolist()[:MAX_ROWS]]
            return {"kind": "table", "rows": rows}
        except Exception as e:
            return {"kind": "binary", "error": f"压缩包解析失败:{e}"}
    if ext == ".pdf" or ct == "application/pdf":
        if len(data) <= 8 * 1024 * 1024:
            return {"kind": "pdf", "content_type": "application/pdf",
                    "data_url": "data:application/pdf;base64," +
                                base64.b64encode(data).decode()}
        return {"kind": "binary", "error": "PDF 超过 8MB,请下载查看"}
    try:
        if ext == ".docx":
            text = _docx(data)
            return {"kind": "text", "format": "markdown",
                    "text": text[:MAX_TEXT], "truncated": len(text) > MAX_TEXT}
        if ext == ".pptx":
            text = _pptx(data)
            return {"kind": "text", "format": "markdown",
                    "text": text[:MAX_TEXT], "truncated": len(text) > MAX_TEXT}
        if ext == ".xlsx":
            return {"kind": "table", "rows": _xlsx(data)}
        if ext == ".csv" or ct == "text/csv":
            text = data.decode("utf-8-sig", "replace")
            rows = [r[:MAX_COLS] for r in csv.reader(io.StringIO(text))][:MAX_ROWS]
            return {"kind": "table", "rows": rows}
    except Exception as e:
        return {"kind": "binary", "error": f"文档解析失败:{e}"}
    if ext in (".html", ".htm") or ct == "text/html":
        text = data.decode("utf-8", "replace")
        return {"kind": "html", "text": text[:MAX_TEXT],
                "truncated": len(text) > MAX_TEXT}
    if ext in TEXT_EXT or ct.startswith("text/") or ct == "application/json":
        text = data.decode("utf-8", "replace")
        return {"kind": "text",
                "format": "markdown" if ext in (".md", ".markdown") else "plain",
                "text": text[:MAX_TEXT], "truncated": len(text) > MAX_TEXT}
    guess = mimetypes.guess_type(name)[0]
    return {"kind": "binary", "content_type": ct or guess or ""}
