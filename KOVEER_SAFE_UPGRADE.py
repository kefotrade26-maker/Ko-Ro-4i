#!/usr/bin/env python3
# KOVEER_SAFE_UPGRADE.py — guarded patches; Python 3.8+, standard library only.
# Default is dry-run. Use --apply to edit; --rollback to restore latest backup.
import argparse, datetime, hashlib, json, os, shutil, sys, tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parent
BACKUPS=ROOT/"_KOVEER_SAFE_BACKUPS"
REPORTS=ROOT/"_KOVEER_SAFE_REPORTS"

def H(b): return hashlib.sha256(b).hexdigest()
def read(p):
    raw=p.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"): enc="utf-16"
    elif raw[:3]==b"\xef\xbb\xbf": enc="utf-8-sig"
    else: enc="utf-8"
    text=raw.decode(enc)
    return text.replace("\r\n","\n"),enc,("\r\n" if "\r\n" in text else "\n"),raw
def encode(s,enc,nl):
    if nl=="\r\n": s=s.replace("\r\n","\n").replace("\n","\r\n")
    if enc=="utf-16": return b"\xff\xfe"+s.encode("utf-16-le")
    if enc=="utf-8-sig": return b"\xef\xbb\xbf"+s.encode("utf-8")
    return s.encode("utf-8")
def atomic(p,b):
    p.parent.mkdir(parents=True,exist_ok=True)
    fd,t=tempfile.mkstemp(dir=str(p.parent),prefix=p.name+".",suffix=".tmp")
    try:
        with os.fdopen(fd,"wb") as f: f.write(b); f.flush(); os.fsync(f.fileno())
        os.replace(t,str(p))
    except Exception:
        try: os.unlink(t)
        except OSError: pass
        raise
def once(s,a,b,label,log):
    n=s.count(a)
    if n!=1: raise RuntimeError("{}: exact anchor count is {}".format(label,n))
    log.append(label); return s.replace(a,b,1)

def build():
    patches={
"zones_api.py":[
('''def _events_to_current(rows):
    cur = {}
    for r in rows:
        key = (r["Symbol"], r["ObjectName"])
        if r["Event"] in ("ADD", "UPDATE", "BASELINE", "ACTIVE"):
            cur[key] = r
        elif r["Event"] == "DELETE":
            cur.pop(key, None)
    return list(cur.values())
''',
'''def _events_to_current(rows):
    cur = {}
    for r in rows:
        key = (r.get("Symbol", ""), r.get("Period", ""), r.get("ObjectName", ""))
        if r.get("Event") in ("ADD", "UPDATE", "BASELINE", "ACTIVE"):
            cur[key] = r
        elif r.get("Event") == "DELETE":
            cur.pop(key, None)
    return list(cur.values())


def _read_scoped_rows(files_dir, prefix, asset, timeframe):
    path = os.path.join(files_dir, "{}_{}_{}.csv".format(prefix, asset, int(timeframe)))
    rows = _read_rows(path)
    if not rows:
        rows = _read_rows(os.path.join(files_dir, prefix + ".csv"))
    wanted = asset.replace("#", "").casefold()
    result = []
    for row in rows:
        symbol = str(row.get("Symbol", "")).strip()
        if symbol.casefold() != asset.casefold() and symbol.replace("#", "").casefold() != wanted:
            continue
        period = str(row.get("Period", "")).strip()
        if period and period != str(int(timeframe)):
            continue
        result.append(row)
    return result
'''),
('''def load_zones(files_dir, asset, time_fn=_parse_time):
    rows = _read_rows(os.path.join(files_dir, ZONES_ACTIVE))
    source = "active"
    if not rows:
        rows = _events_to_current(
            _read_rows(os.path.join(files_dir, ZONES_EVENTS)))
        source = "events" if rows else "none"

    names = {asset.lower(), asset.replace("#", "").lower()}
''',
'''def load_zones(files_dir, asset, time_fn=_parse_time, timeframe=1):
    if not asset or os.path.basename(str(asset)) != str(asset):
        return {"asset": asset, "source": "none", "zones": []}
    rows = _read_scoped_rows(files_dir, "KoveerEa_Zones_Active", asset, timeframe)
    source = "active"
    if not rows:
        event_rows = _read_scoped_rows(files_dir, "KoveerEa_Zones_Events", asset, timeframe)
        rows = _events_to_current(event_rows)
        source = "events" if rows else "none"
    names = {asset.lower(), asset.replace("#", "").lower()}
''')],
"chart_api.py":[
('''_ZONES_DIR = _zos.environ.get(
    "KOVEER_FILES_DIR",
    _zos.path.join(_zos.path.dirname(_zos.path.abspath(__file__)), "Files"),
)


@chart_bp.route("/api/zones")
def api_zones():
    asset = _zreq.args.get("asset", "").strip()
    if not asset:
        return _zjson({"ok": False, "error": "asset required"}), 400
    data = _load_zones(_ZONES_DIR, asset)
    data["ok"] = True
    return _zjson(data)
''',
'''# Same runtime Files directory as the bridge; optional explicit MT4 override.
_ZONES_DIR = _zos.environ.get("KOVEER_FILES_DIR", FILES_DIR)


@chart_bp.route("/api/zones")
def api_zones():
    asset = _zreq.args.get("asset", "").strip()
    if not asset:
        return _zjson({"ok": False, "error": "asset required"}), 400
    if not _valid_asset_name(asset):
        return _zjson({"ok": False, "error": "invalid asset name"}), 400
    try:
        timeframe = int(_zreq.args.get("timeframe", "1"))
    except (TypeError, ValueError):
        return _zjson({"ok": False, "error": "invalid timeframe"}), 400
    if timeframe < 1 or timeframe > 43200:
        return _zjson({"ok": False, "error": "invalid timeframe"}), 400
    data = _load_zones(_ZONES_DIR, asset, timeframe=timeframe)
    data["ok"] = True
    return _zjson(data)
''')],
"Indicators/LIVE/KOVEER 14 PM - HTF - SMC.mq4":[
('''input int    DistancePoints      = 0;
input int    StabilizationTicks  = 1;
input int    CooldownCandles     = 5;
''',
'''input int    DistancePoints      = 0;
input int    StabilizationTicks  = 1;
input int    CooldownCandles     = 5;
// false preserves intrabar behavior; true evaluates the last closed candle.
input bool   UseClosedBarSignals = false;
'''),
('''    int total    = Bars(NULL, HTF_Timeframe);
    int scanBars = MathMin(HTF_StructureScanBars, total - 2);
    int minBars  = HTF_FractalLookback * 2 + 5;
''',
'''    int total    = Bars(NULL, HTF_Timeframe);
    int lb       = MathMax(1, HTF_FractalLookback);
    int scanBars = MathMin(HTF_StructureScanBars, total - 1 - 2 * lb);
    int minBars  = lb * 2 + 5;
'''),
('''    for(int s = scanBars; s >= 1; s--) {
       if(IsHTFSwingHigh(s, HTF_FractalLookback)) {
          lastHigh  = iHigh(NULL, HTF_Timeframe, s);
          lastHighT = iTime(NULL, HTF_Timeframe, s);
       }
       if(IsHTFSwingLow(s, HTF_FractalLookback)) {
          lastLow  = iLow(NULL, HTF_Timeframe, s);
          lastLowT = iTime(NULL, HTF_Timeframe, s);
       }

       double   c  = iClose(NULL, HTF_Timeframe, s);
''',
'''    for(int s = scanBars; s >= 1; s--) {
       // Confirm candidate only after its newer lb candles have closed.
       int confirmedShift = s + lb;
       if(IsHTFSwingHigh(confirmedShift, lb)) {
          lastHigh  = iHigh(NULL, HTF_Timeframe, confirmedShift);
          lastHighT = iTime(NULL, HTF_Timeframe, confirmedShift);
       }
       if(IsHTFSwingLow(confirmedShift, lb)) {
          lastLow  = iLow(NULL, HTF_Timeframe, confirmedShift);
          lastLowT = iTime(NULL, HTF_Timeframe, confirmedShift);
       }
       double   c  = iClose(NULL, HTF_Timeframe, s);
'''),
('''       gHTF_Ema   = iMA(NULL, HTF_Timeframe, HTF_EMA_Period, 0, MODE_EMA, PRICE_CLOSE, 0);
       gHTF_Price = iClose(NULL, HTF_Timeframe, 0);
''',
'''       // Shift 0 is still forming; use the last completed HTF candle.
       gHTF_Ema   = iMA(NULL, HTF_Timeframe, HTF_EMA_Period, 0, MODE_EMA, PRICE_CLOSE, 1);
       gHTF_Price = iClose(NULL, HTF_Timeframe, 1);
'''),
('''          int htfShift = iBarShift(NULL, HTF_Timeframe, gTime[currentTFShift], false);
          if(htfShift < 0) htfShift = 0;
          ema   = iMA(NULL, HTF_Timeframe, HTF_EMA_Period, 0, MODE_EMA, PRICE_CLOSE, htfShift);
          price = iClose(NULL, HTF_Timeframe, htfShift);
''',
'''          int htfShift = iBarShift(NULL, HTF_Timeframe, gTime[currentTFShift], false);
          if(htfShift < 0) return true;
          // The containing HTF candle was not closed at this lower-TF time.
          htfShift++;
          if(htfShift >= Bars(NULL, HTF_Timeframe)) return true;
          ema   = iMA(NULL, HTF_Timeframe, HTF_EMA_Period, 0, MODE_EMA, PRICE_CLOSE, htfShift);
          price = iClose(NULL, HTF_Timeframe, htfShift);
''')]
}
    outputs={}; originals={}; details={}
    for rel,reps in patches.items():
        p=ROOT/rel
        if not p.is_file(): raise RuntimeError("Missing required file: "+rel)
        s,bom,nl,raw=read(p); originals[rel]=raw; log=[]
        for a,b in reps: s=once(s,a,b,rel,log)
        if rel.endswith(".mq4"):
            x=s.find("    // Live signal\n"); y=s.find("    // Weak warnings",x)
            if x<0 or y<=x: raise RuntimeError("Live signal section not found")
            block=s[x:y]
            if block.count("EvaluateSignal(0,")!=1: raise RuntimeError("Expected one live signal call")
            block=block.replace("    // Live signal\n    if(rates_total > 2) {",
                "    // Live signal: intrabar by default, or last closed candle.\n"
                "    if(rates_total > 2) {\n       int signalShift = UseClosedBarSignals ? 1 : 0;",1)
            block=block.replace("[0]","[signalShift]")
            block=block.replace("EvaluateSignal(0,","EvaluateSignal(signalShift,")
            block=block.replace("CalculateActiveScore(0,","CalculateActiveScore(signalShift,")
            block=block.replace("GetContributors(liveSig, 0)","GetContributors(liveSig, signalShift)")
            block=block.replace('GetTFString(Period()), score, contribs, "Live");',
                'GetTFString(Period()), score, contribs,\n'
                '                                                  (UseClosedBarSignals ? "Closed-Bar" : "Live-Intrabar"));')
            s=s[:x]+block+s[y:]
            log.append("selectable closed-bar mode; CSV distinguishes Live-Intrabar/Closed-Bar")
        outputs[rel]=encode(s,bom,nl)
        details[rel]={"patches":log,"before_sha256":H(raw),"after_sha256":H(outputs[rel])}

    # Add ignore rules without overwriting existing user rules.
    gi=ROOT/".gitignore"
    rules=["# Koveer secrets","session.har","*.har","","__pycache__/","*.py[cod]",
           ".venv/","venv/","history/","logs/","Reports/","_KOVEER_SAFE_BACKUPS/","_KOVEER_SAFE_REPORTS/"]
    if gi.exists():
        raw=gi.read_bytes(); current=raw.decode("utf-8",errors="replace")
        missing=[r for r in rules if r and r not in current.splitlines()]
        if missing:
            sep="" if not current or current.endswith(("\n","\r")) else "\n"
            outputs[".gitignore"]=(current+sep+"\n".join(missing)+"\n").encode()
            originals[".gitignore"]=raw
            details[".gitignore"]={"patches":["append missing ignore rules"],"before_sha256":H(raw),"after_sha256":H(outputs[".gitignore"])}
    else:
        data=("\n".join(rules)+"\n").encode()
        outputs[".gitignore"]=data
        details[".gitignore"]={"patches":["create security/runtime ignore rules"],"before_sha256":None,"after_sha256":H(data)}
    if not (ROOT/"README.md").exists():
        lines=["# Curva Koveer99","","Pocket Option WebSocket to MT4 bridge, multi-asset runner, CSV/HST writers,",
          "local dashboard, chart API, and MT4 zone/indicator tools.","",
          "Runtime active-assets control file: `MQL4/Files/active_assets.txt` (JSON list).",
          "EA zone files are scoped by symbol and timeframe, e.g.",
          "`KoveerEa_Zones_Active_EURUSD_otc_1.csv`.",
          "Endpoint: `/api/zones?asset=EURUSD_otc&timeframe=1`.","","",
          "Never commit `session.har`, cookies, tokens, API keys, or customer data.",
          "If a HAR was public, revoke/refresh its session and purge it from Git history.",
          "No license is declared here; confirm ownership and distribution terms before adding one.",
          "Compile MQ4 in MetaEditor and validate on a demo account."]
        data=("\n".join(lines)+"\n").encode()
        outputs["README.md"]=data
        details["README.md"]={"patches":["create project/security documentation"],"before_sha256":None,"after_sha256":H(data)}
    return outputs,originals,details

def report(status,details,errors=None,backup=None):
    REPORTS.mkdir(parents=True,exist_ok=True)
    stamp=datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    obj={"status":status,"time":datetime.datetime.now().astimezone().isoformat(),
      "root":str(ROOT),"details":details,"errors":errors or [],
      "backup":str(backup) if backup else None,
      "warnings":["Public session.har must be revoked and purged from Git history separately.",
                  "Compile/test MQ4 in MetaEditor/MT4.","Verify broker time offset; this tool does not guess it."]}
    p=REPORTS/("upgrade_"+stamp+".json")
    p.write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding="utf-8")
    print("Report:",p)

def dry():
    try:
        _,_,d=build()
        print("DRY-RUN OK — no project files changed.")
        for k,v in d.items():
            print("\n"+k)
            for q in v["patches"]: print("  +",q)
        report("dry_run_ok",d); return 0
    except Exception as e:
        print("DRY-RUN BLOCKED:",e); report("dry_run_blocked",{},[str(e)]); return 2

def apply():
    outputs,originals,details=build()
    stamp=datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup=BACKUPS/stamp; backup.mkdir(parents=True,exist_ok=False)
    manifest={"files":[]}
    for rel,raw in originals.items():
        dest=backup/rel; dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(str(ROOT/rel),str(dest))
        manifest["files"].append({"path":rel,"backup":str(dest.relative_to(ROOT)),
          "before_sha256":H(raw),"after_sha256":H(outputs[rel]),"existed":True})
    for rel,data in outputs.items():
        if rel not in originals:
            manifest["files"].append({"path":rel,"backup":None,"before_sha256":None,
              "after_sha256":H(data),"existed":False})
    (backup/"manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
    written=[]
    try:
        for rel,data in outputs.items(): atomic(ROOT/rel,data); written.append(rel)
        for rel,data in outputs.items():
            if H((ROOT/rel).read_bytes())!=H(data): raise RuntimeError("Integrity failure: "+rel)
    except Exception:
        for rel in reversed(written):
            e=next(x for x in manifest["files"] if x["path"]==rel)
            if e["existed"]: atomic(ROOT/rel,(ROOT/e["backup"]).read_bytes())
            elif (ROOT/rel).exists(): (ROOT/rel).unlink()
        raise
    print("APPLY OK. Backup:",backup); report("apply_ok",details,backup=backup); return 0

def rollback():
    ms=sorted(BACKUPS.glob("*/manifest.json"),key=lambda p:p.stat().st_mtime,reverse=True)
    if not ms: print("No backup manifest found."); return 2
    mf=ms[0]; m=json.loads(mf.read_text(encoding="utf-8")); done=[]
    for e in reversed(m["files"]):
        target=ROOT/e["path"]
        if e["existed"]:
            b=ROOT/e["backup"]
            if not b.is_file(): raise RuntimeError("Backup missing: "+str(b))
            atomic(target,b.read_bytes())
        elif target.is_file() and H(target.read_bytes())==e["after_sha256"]: target.unlink()
        done.append(e["path"])
    print("ROLLBACK OK:",mf); report("rollback_ok",{"restored":done},backup=mf.parent); return 0

if __name__=="__main__":
    ap=argparse.ArgumentParser()
    g=ap.add_mutually_exclusive_group()
    g.add_argument("--apply",action="store_true")
    g.add_argument("--rollback",action="store_true")
    ap.add_argument("--dry-run",action="store_true")
    a=ap.parse_args()
    try: code=rollback() if a.rollback else apply() if a.apply else dry()
    except Exception as e:
        print("STOPPED SAFELY:",repr(e)); report("failed_safely",{},[repr(e)]); code=1
    sys.exit(code)
