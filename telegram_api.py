import io
import json
import logging
import math
from threading import Lock
import re
import time
import unicodedata
import zipfile

import requests

from art import static_png

INITIAL_BATCH_SIZE = 50
LEGACY_FAST_PART_SIZE = 25

class PublishStopped(Exception):
    pass

def stop_if_requested(cancel):
    if cancel is not None and cancel.is_set():
        raise PublishStopped()

class TelegramError(Exception):
    def __init__(self, code, message, retry_after=0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after

class Telegram:
    def __init__(self, token):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+",token):
            raise ValueError("Укажите токен BotFather в TELEGRAM_BOT_TOKEN.")
        self.base=f"https://api.telegram.org/bot{token}/"
        self._pack_lock = Lock()
        self._next_pack_write = 0.0

    _PACK_WRITES = {"createNewStickerSet", "addStickerToSet"}

    def call(self, method, files=None, on_limit=None, cancel=None, **data):
        if method=="answerCallbackQuery":
            return self._request(method,files,data,attempts=1,timeout=(2,3))
        if method not in self._PACK_WRITES:
            return self._request(method, files, data, attempts=5)
        while not self._pack_lock.acquire(timeout=.25):
            stop_if_requested(cancel)
        try:
            stop_if_requested(cancel)
            delay = self._next_pack_write - time.monotonic()
            if delay > 0:
                if delay>1 and on_limit:
                    on_limit(math.ceil(delay))
                if cancel is None:
                    time.sleep(delay)
                elif cancel.wait(delay):
                    raise PublishStopped()
            return self._request(method,files,data,attempts=10,on_limit=on_limit,cancel=cancel)
        finally:
            self._next_pack_write = max(self._next_pack_write, time.monotonic() + .5)
            self._pack_lock.release()

    def _request(self, method, files, data, attempts, on_limit=None, cancel=None, timeout=(8,42)):
        fields={key:json.dumps(value,ensure_ascii=False) if isinstance(value,(dict,list,bool)) else value
                for key,value in data.items() if value is not None}
        for attempt in range(attempts):
            stop_if_requested(cancel)
            try:
                response=requests.post(self.base+method,data=fields,files=files,timeout=timeout)
                payload=response.json()
            except (requests.RequestException,ValueError):
                if method in self._PACK_WRITES or attempt+1==attempts:
                    raise TelegramError(0,"Сетевой сбой Telegram. Попробуйте продолжить публикацию.")
                time.sleep(min(2**attempt,8))
                continue
            if payload.get("ok"):
                return payload["result"]
            code=payload.get("error_code",response.status_code)
            description=payload.get("description","Telegram вернул ошибку.")
            retry_after = 0
            if code == 429:
                delay_in_message = re.search(r"retry after (\d+)",description,re.IGNORECASE)
                suggested = payload.get("parameters",{}).get("retry_after")
                retry_after = max(1,int(suggested or (delay_in_message[1] if delay_in_message else 2)))
                if on_limit:
                    on_limit(retry_after)
                if method in self._PACK_WRITES:
                    self._next_pack_write = max(self._next_pack_write,time.monotonic()+retry_after+1)
                if attempt+1 < attempts:
                    logging.debug("Telegram limited %s. Retrying in %ds (%d/%d).",
                                    method,retry_after,attempt+1,attempts-1)
                    if cancel is None:
                        time.sleep(retry_after+1)
                    elif cancel.wait(retry_after+1):
                        raise PublishStopped()
                    continue
            raise TelegramError(code,description,retry_after)

_TRANSLIT = str.maketrans(dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюя",
    ("a","b","v","g","d","e","zh","z","i","y","k","l","m","n","o","p","r","s","t","u","f",
     "kh","ts","ch","sh","shch","","y","","e","yu","ya"))) | {"ё":"yo"})

def slug(title):
    latin=unicodedata.normalize("NFKD",title.lower().translate(_TRANSLIT))
    latin="".join(c for c in latin if not unicodedata.combining(c))
    plain=re.sub("[^a-z0-9]+","_",latin).strip("_")
    return plain if plain and plain[0].isalpha() else "pack"+("_"+plain if plain else "")

def make_short_name(title, username, suffix, stamp=""):
    ending=f"_by_{username.lower()}"
    addition="_".join(x for x in (suffix,stamp) if x)
    if addition:
        addition="_"+addition
    return slug(title)[:64-len(ending)-len(addition)].rstrip("_")+addition+ending

class Publisher:
    def __init__(self, api, catalog, username):
        self.api,self.catalog,self.username=api,catalog,username

    def current(self,name):
        try:
            return self.api.call("getStickerSet",name=name)
        except TelegramError as error:
            if error.code==400 and ("STICKERSET_INVALID" in str(error) or "not found" in str(error).lower()):
                return None
            raise

    def inputs(self, items, design, custom, animated=True):
        stickers,files=[],{}
        for j,key in enumerate(items):
            doc,tgs=self.catalog.files(key,design)
            use_tgs=animated and len(tgs)<=65536
            field=f"image{j}"
            if use_tgs:
                files[field]=(field+".tgs",tgs,"application/x-tgsticker")
            else:
                size=100 if custom else 512
                frame=self.catalog.entries[key]["frame"]
                files[field]=(field+".png",static_png(doc,frame,size),"image/png")
            stickers.append({"sticker":f"attach://{field}","format":"animated" if use_tgs else "static",
                             "emoji_list":[self.catalog.entries[key]["emoji"] or "✨"]})
        return stickers,files

    @staticmethod
    def can_fallback(error):
        reason=str(error).upper()
        return error.code==400 and any(x in reason for x in (
            "STICKER_PNG", "TGS", "STICKER_FILE", "ANIMATED", "DIMENSIONS", "STICKER_FORMAT"))

    def add(self, name, key, design, custom, user_id, on_limit, cancel=None):
        stickers,files=self.inputs([key],design,custom)
        try:
            self.api.call("addStickerToSet",files=files,user_id=user_id,name=name,sticker=stickers[0],on_limit=on_limit,cancel=cancel)
            return stickers[0]["format"]=="static"
        except TelegramError as error:
            if stickers[0]["format"]=="static" or not self.can_fallback(error):
                raise
            stickers,files=self.inputs([key],design,custom,animated=False)
            self.api.call("addStickerToSet",files=files,user_id=user_id,name=name,sticker=stickers[0],on_limit=on_limit,cancel=cancel)
            return True

    def create(self, name, title, initial, design, custom, user_id, on_limit, references=None, cancel=None):
        parameters={"user_id":user_id,"name":name,"title":title,
                    "sticker_type":"custom_emoji" if custom else "regular"}

        def send(stickers,files):
            self.api.call("createNewStickerSet",files=files or None,stickers=stickers,
                          on_limit=on_limit,cancel=cancel,**parameters)
            return len(stickers),sum(x["format"]=="static" for x in stickers)

        if references and all(key in references for key in initial):
            stickers=[{"sticker":references[key],"format":"animated",
                       "emoji_list":[self.catalog.entries[key]["emoji"] or "✨"]} for key in initial]
            try:
                return send(stickers,None)
            except TelegramError as error:
                if not self.can_fallback(error) and not (error.code==400 and
                        any(term in str(error).upper() for term in ("FILE_REFERENCE","FILE_IDENTIFIER","FILE_ID","WRONG FILE","STICKERSET_TYPE"))):
                    raise

        try:
            return send(*self.inputs(initial,design,custom))
        except TelegramError as error:
            if not self.can_fallback(error):
                raise
        for animated in (True,False):
            try:
                return send(*self.inputs(initial[:1],design,custom,animated=animated))
            except TelegramError as error:
                if not animated or not self.can_fallback(error):
                    raise

    @staticmethod
    def plans(selected, mode, strategy):
        part_size=LEGACY_FAST_PART_SIZE if strategy=="fast" else INITIAL_BATCH_SIZE
        if strategy=="fast" or (strategy=="batch" and len(selected)>part_size):
            for label,custom in (("emoji",True),("stickers",False)):
                if mode not in (label,"both"):
                    continue
                for index in range(0,len(selected),part_size):
                    number=index//part_size+1
                    title="Эмодзи" if custom else "Стикеры"
                    yield f"{strategy}_{label}_{number}",f"{title} · {number}",selected[index:index+part_size],custom
            return
        if mode in ("emoji","both"):
            yield "emoji","Эмодзи",selected,True
        if mode in ("stickers","both"):
            batches=[selected[j:j+120] for j in range(0,len(selected),120)]
            for j,batch in enumerate(batches,1):
                suffix=f"_{j}" if len(batches)>1 else ""
                label=f" · {j}" if len(batches)>1 else ""
                yield "stickers"+suffix,"Стикеры"+label,batch,False

    def targets(self, job):
        strategy=job.get("strategy","standard")
        plans=list(self.plans(job["selected"],job["format"],strategy))
        for label,link_label,batch,custom in plans:
            suffix=label if len(plans)>1 or strategy=="fast" else ""
            name=make_short_name(job["title"],self.username,suffix,job["stamp"])
            title=job["title"]
            if label[-1:].isdigit():
                number=label.rsplit("_",1)[1]
                extra=" · "+number
                title=title[:64-len(extra)]+extra
            route="addemoji" if custom else "addstickers"
            yield name,title,link_label,f"https://t.me/{route}/{name}",batch,custom

    def ready(self, job):
        targets=list(self.targets(job))
        links=[]
        confirmed=0
        for name,_,label,url,batch,_ in targets:
            existing=self.current(name)
            if existing and existing["stickers"]:
                count=len(existing["stickers"])
                confirmed+=count
                links.append((f"{label} · {count}/{len(batch)}",url))
        return links,confirmed,sum(len(batch) for _,_,_,_,batch,_ in targets)

    def publish(self, user_id, job, report, report_wait=None, cancel=None):
        targets=list(self.targets(job))
        total=sum(len(batch) for _,_,_,_,batch,_ in targets)
        completed=static_count=0
        references={}
        links=[]
        def wait_for_telegram(seconds):
            if report_wait:
                report_wait(completed,total,seconds)

        stop_if_requested(cancel)
        remaining=job.get("retry_until",0)-time.time()
        if remaining>0:
            if report_wait:
                report_wait(job.get("published_count",0),total,math.ceil(remaining))
            if cancel is None:
                time.sleep(remaining)
            elif cancel.wait(remaining):
                raise PublishStopped()

        for name,title,link_label,url,batch,custom in targets:
            stop_if_requested(cancel)
            existing=self.current(name)
            if existing is None:
                initial=batch[:INITIAL_BATCH_SIZE]
                count,fallback=self.create(name,title,initial,job,custom,user_id,wait_for_telegram,
                                           references if not custom else None,cancel)
                static_count+=fallback
            else:
                count=len(existing["stickers"])
                static_count+=sum(not item.get("is_animated") and not item.get("is_video")
                                  for item in existing["stickers"])
                if count>len(batch):
                    raise RuntimeError("У этого имени уже есть другой набор.")
            completed+=count
            report(completed,total)
            for key in batch[count:]:
                stop_if_requested(cancel)
                static_count+=self.add(name,key,job,custom,user_id,wait_for_telegram,cancel)
                completed+=1
                report(completed,total)
            if custom and job["format"]=="both":
                try:
                    current=self.current(name)
                except TelegramError:
                    current=None
                if current and len(current["stickers"])==len(batch):
                    for key,sticker in zip(batch,current["stickers"]):
                        if sticker.get("is_animated") and sticker.get("file_id"):
                            references[key]=sticker["file_id"]
            links.append((link_label,url))
        return links,static_count

def export_design(catalog, design):
    """Prepare a ZIP locally without creating a Telegram sticker set."""
    buffer=io.BytesIO()
    stem=slug(design["title"])[:44]
    with zipfile.ZipFile(buffer,"w",compression=zipfile.ZIP_STORED) as archive:
        for index,key in enumerate(design["selected"],1):
            doc,tgs=catalog.files(key,design)
            name=f"{stem}_{index:03d}"
            if len(tgs)<=65536:
                archive.writestr(name+".tgs",tgs)
                continue
            frame=catalog.entries[key]["frame"]
            if design["format"] in ("emoji","both"):
                archive.writestr("emoji/"+name+".png",static_png(doc,frame,100))
            if design["format"] in ("stickers","both"):
                archive.writestr("stickers/"+name+".png",static_png(doc,frame,512))
    return stem+".zip",buffer.getvalue()
