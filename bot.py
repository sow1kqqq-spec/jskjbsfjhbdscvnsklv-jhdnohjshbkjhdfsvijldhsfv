import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from queue import Empty, SimpleQueue
from pathlib import Path
import re
import secrets
from threading import Event
import time
from zipfile import BadZipFile

from art import Catalog, DATA
from bot_config import read_config
from telegram_api import INITIAL_BATCH_SIZE, PublishStopped, Publisher, Telegram, TelegramError, export_design

PALETTE = [
    ("Белый","FFFFFF"),("Чёрный","121621"),("Серый","8A94A6"),
    ("Красный","E34252"),("Бордовый","851B42"),("Розовый","F16AAB"),
    ("Оранжевый","F78C22"),("Жёлтый","F5D34C"),("Лайм","A8DC43"),
    ("Зелёный","2BB574"),("Бирюзовый","23C6BC"),("Голубой","59BFFA"),
    ("Синий","305BC9"),("Фиолетовый","874FD9"),("Сиреневый","B994EF"),
]
STYLES = {
    "fill":"Цвет рисунка",
    "ink":"Цвет текста",
    "outline":"Цвет обводки",
}

def rgb(hex_code):
    if not re.fullmatch(r"#?[0-9a-fA-F]{6}",hex_code):
        raise ValueError("Введите цвет в формате #1EA7FF.")
    code=hex_code.lstrip("#")
    return [int(code[j:j+2],16)/255 for j in (0,2,4)]

class Bot:
    def __init__(self, api, catalog, state_path, config=None):
        self.api,self.catalog,self.state_path = api,catalog,state_path
        self.config=config
        self.publisher=Publisher(api,catalog,api.call("getMe")["username"])
        self.states=json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        for state in self.states.values():
            if state["step"] in ("publishing","stopping"):
                state["step"]="confirm"
        self.pool=ThreadPoolExecutor(max_workers=2)
        self.jobs={}
        self.stop_events={}
        self.lookups={}
        self.exports={}
        self.export_pool=ThreadPoolExecutor(max_workers=1)
        self.progress_messages={}
        self.publication_progress=SimpleQueue()
        self.grid_file_ids={}
        self.offset=0

    def save(self):
        self.state_path.parent.mkdir(parents=True,exist_ok=True)
        temporary=self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.states,ensure_ascii=False),encoding="utf-8")
        temporary.replace(self.state_path)

    @staticmethod
    def button(state,text,action):
        return {"text":text,"callback_data":state["nonce"]+":"+action}

    def send(self,chat,text,rows=None):
        return self.api.call("sendMessage",chat_id=chat,text=text,
                             reply_markup={"inline_keyboard":rows} if rows else None)

    def start(self,chat,user):
        self.states[str(user)]={"step":"title","nonce":secrets.token_hex(4),
                                "stamp":secrets.token_hex(3),"selected":[]}
        self.save()
        self.send(chat,"Как назвать пак? Это название будет видно в Telegram. До 64 символов.")

    def show_formats(self,chat,state):
        row=[self.button(state,name,"format/"+value) for name,value in
             (("Эмодзи","emoji"),("Стикеры","stickers"),("Оба","both"))]
        self.send(chat,"Выбери формат.",[row])

    def show_scope(self,chat,state):
        self.send(chat,"Какие шаблоны взять?",[
            [self.button(state,"Весь пак","all")],
            [self.button(state,"Выбрать отдельно","pick")]])

    def grid(self,chat,state,new_page=False):
        items=self.catalog.order
        page=state["page"]
        subset=items[page*30:page*30+30]
        selected=set(state["selected"])
        buttons=[]
        for j,key in enumerate(subset):
            number=page*30+j+1
            if j%6==0:
                buttons.append([])
            buttons[-1].append(self.button(state,("✓ " if key in selected else "")+str(number),"pick/"+key))
        nav=[]
        if page>0:
            nav.append(self.button(state,"‹ Назад","page/"+str(page-1)))
        if (page+1)*30<len(items):
            nav.append(self.button(state,"Вперёд ›","page/"+str(page+1)))
        if nav:
            buttons.append(nav)
        buttons.append([self.button(state,"Готово · "+str(len(selected)),"done")])
        caption=f"Страница {page+1} из {(len(items)+29)//30}. Выбрано {len(selected)}."
        params={"chat_id":chat,"reply_markup":{"inline_keyboard":buttons}}
        if "grid_message" in state and not new_page:
            self.api.call("editMessageCaption",message_id=state["grid_message"],caption=caption,**params)
            return
        file_id=self.grid_file_ids.get(page)
        files=None if file_id else {"animation":self.catalog.grid_media(page)}
        if "grid_message" not in state:
            sent=self.api.call("sendAnimation",files=files,animation=file_id,caption=caption,**params)
            state["grid_message"]=sent["message_id"]
        else:
            sent=self.api.call("editMessageMedia",files=files,message_id=state["grid_message"],
                               media={"type":"animation","media":file_id or "attach://animation",
                                      "caption":caption},**params)
        uploaded_id=sent.get("animation",{}).get("file_id")
        if uploaded_id:
            self.grid_file_ids[page]=uploaded_id

    def palette(self,chat,state):
        kind=state["step"]
        buttons=[[self.button(state,name,f"color/{kind}/"+code) for name,code in PALETTE[j:j+3]]
                 for j in range(0,len(PALETTE),3)]
        if kind in ("fill","outline"):
            buttons.append([self.button(state,"Как в шаблоне",f"color/{kind}/keep")])
        if kind=="outline":
            buttons.append([self.button(state,"Без обводки",f"color/{kind}/none")])
        self.send(chat,STYLES[kind]+". Выбери оттенок или отправь свой HEX, например #1EA7FF.",buttons)

    def accept_color(self,chat,state,value):
        kind=state["step"]
        state[kind] = (None if kind=="fill" else "keep") if value=="keep" else value
        sequence=list(STYLES)
        index=sequence.index(kind)
        if index+1<len(sequence):
            state["step"]=sequence[index+1]
            self.palette(chat,state)
        else:
            state["step"]="confirm"
            self.confirm(chat,state)

    def confirm(self,chat,state):
        formats={"emoji":"эмодзи","stickers":"стикеры","both":"эмодзи и стикеры"}
        text=(f"{state['title']}\nФормат: {formats[state['format']]}\n"
              f"Шаблонов: {len(state['selected'])}\nНик: {state['nickname']}")
        if state.get("handle"):
            text+=f"\nЮз на карточке: {state['handle']}"
        publish=[[self.button(state,"Опубликовать","publish_fast")]]
        if len(state["selected"])>INITIAL_BATCH_SIZE:
            parts=(len(state["selected"])+INITIAL_BATCH_SIZE-1)//INITIAL_BATCH_SIZE
            publish=[[self.button(state,f"Быстрая публикация · {parts} части на формат","publish_fast")],
                     [self.button(state,"Опубликовать целиком","publish")]]
        self.send(chat,text,[*publish,
                             [self.button(state,"Получить готовый пак","result"),
                              self.button(state,"Скачать ZIP","zip")],
                             [self.button(state,"Начать заново","restart")]])

    def finish_selection(self,chat,state):
        if not state["selected"]:
            raise ValueError("Выбери хотя бы один шаблон.")
        state["step"]="nickname"
        self.send(chat,"Отправь ник или надпись для эмодзи. До 32 символов.")

    def text(self,chat,user,state,value):
        command=value.split(maxsplit=1)[0].split("@")[0]
        if command in ("/start","/new"):
            self.start(chat,user)
            return
        if command=="/rebuild":
            if state and state.get("selected") and "outline" in state and state["step"] in ("confirm","finished"):
                state["stamp"]=secrets.token_hex(3)
                state["published_count"]=0
                self.begin_publish(chat,user,state,"batch")
            else:
                self.send(chat,"Сначала настрой шаблоны, надпись и цвета.")
            return
        if command in ("/resume","/fast"):
            if state and state["step"]=="confirm":
                self.begin_publish(chat,user,state,"batch" if command=="/fast" else None)
            else:
                self.send(chat,"Нет черновика для публикации. Для нового пака отправь /start.")
            return
        if not state:
            self.start(chat,user)
            return
        step=state["step"]
        if step=="title":
            if not 1<=len(value)<=64 or "\n" in value or any(ord(c)<32 for c in value):
                raise ValueError("Название должно быть одной строкой до 64 символов.")
            state["title"],state["step"]=value,"format"
            self.show_formats(chat,state)
        elif step=="nickname":
            self.catalog.font.check(value)
            state["nickname"]=value
            need_card=any(slot["role"]=="handle" for key in state["selected"]
                          for slot in self.catalog.entries[key]["slots"])
            if need_card:
                state["step"]="handle"
                self.send(chat,"Отправь @юзернейм для нижней строки карточки.")
            else:
                state["handle"],state["step"]=None,"fill"
                self.palette(chat,state)
        elif step=="handle":
            if not re.fullmatch(r"@?[A-Za-z0-9_]{1,31}",value):
                raise ValueError("Отправь юзернейм латиницей, например @defdefn.")
            value="@"+value.lstrip("@")
            self.catalog.font.check(value)
            state["handle"],state["step"]=value,"fill"
            self.palette(chat,state)
        elif step in STYLES:
            self.accept_color(chat,state,rgb(value))
        elif step=="confirm":
            self.confirm(chat,state)
        else:
            self.send(chat,"Используй кнопки под предыдущим сообщением.")

    def acknowledge(self, query_id, text=None):
        data={"callback_query_id":query_id}
        if text is not None:
            data["text"]=text
        try:
            self.api.call("answerCallbackQuery",**data)
        except TelegramError as error:
            logging.debug("Callback notification unavailable: %s",error)

    def callback(self,callback,chat,user,state):
        nonce,_,action=callback.get("data","").partition(":")
        query=callback["id"]
        if not state or nonce!=state["nonce"]:
            self.acknowledge(query,"Это меню уже закрыто.")
            return
        if state["step"]=="grid" and action.startswith(("pick/","page/")):
            if tuple(state.get("ordered",()))!=self.catalog.order:
                state["ordered"]=list(self.catalog.order)
                state["page"]=min(state["page"],(len(self.catalog.order)-1)//30)
                self.acknowledge(query,"Порядок обновился. Выбери шаблон по его новому номеру.")
                self.grid(chat,state,new_page=True)
                return
        if action=="done" and state["step"]=="grid" and not state["selected"]:
            self.acknowledge(query,"Сначала выбери шаблоны.")
            return
        self.acknowledge(query)
        step=state["step"]
        if action=="restart" and step in ("confirm","finished"):
            self.start(chat,user)
        elif step=="format" and action.startswith("format/"):
            value=action.rsplit("/",1)[1]
            if value not in ("emoji","stickers","both"):
                return
            state["format"],state["step"]=value,"scope"
            self.show_scope(chat,state)
        elif step=="scope" and action in ("all","pick"):
            state["ordered"]=list(self.catalog.order)
            state["page"]=0
            if action=="all":
                state["selected"]=state["ordered"].copy()
                self.finish_selection(chat,state)
            else:
                state["step"]="grid"
                self.grid(chat,state)
        elif step=="grid" and action.startswith("page/"):
            value=action.rsplit("/",1)[1]
            if value.isascii() and value.isdigit() and 0<=int(value)*30<len(state["ordered"]):
                new=int(value)
                if new!=state["page"]:
                    state["page"]=new
                    self.grid(chat,state,new_page=True)
        elif step=="grid" and action.startswith("pick/"):
            key=action.split("/")[1]
            start=state["page"]*30
            if key in state["ordered"][start:start+30]:
                if key in state["selected"]:
                    state["selected"].remove(key)
                else:
                    state["selected"].append(key)
                self.grid(chat,state)
        elif step=="grid" and action=="done":
            self.finish_selection(chat,state)
        elif step in STYLES and action.startswith(f"color/{step}/"):
            value=action.rsplit("/",1)[1]
            if (value=="keep" and step in ("fill","outline")) or (value=="none" and step=="outline"):
                self.accept_color(chat,state,value)
            elif any(code==value for _,code in PALETTE):
                self.accept_color(chat,state,rgb(value))
        elif step=="confirm" and action in ("publish","publish_fast") and user not in self.jobs:
            self.begin_publish(chat,user,state,"batch" if action=="publish_fast" else "standard")
        elif action=="zip":
            self.begin_export(chat,user,state)
        elif action=="result":
            self.request_result(chat,user,state)
        elif action=="continue" and state["step"]=="confirm":
            self.begin_publish(chat,user,state)

    def begin_export(self,chat,user,state,automatic=False):
        if not state or not state.get("selected") or "outline" not in state:
            self.send(chat,"Сначала выбери шаблоны, надпись и цвета.")
            return
        if user in self.exports:
            if not automatic:
                self.send(chat,"ZIP уже готовится.")
            return
        stamp=state["stamp"]
        if automatic and state.get("zip_sent_stamp")==stamp:
            return
        if not automatic:
            self.send(chat,"Собираю ZIP с готовыми файлами.")
        job=json.loads(json.dumps(state))
        self.exports[user]=(chat,stamp,self.export_pool.submit(self.send_export,chat,job))

    def send_export(self,chat,job):
        name,content=export_design(self.catalog,job)
        self.api.call("sendDocument",files={"document":(name,content,"application/zip")},chat_id=chat,
                      caption="Готовые файлы. Их можно загрузить в @Stickers.",
                      reply_markup={"inline_keyboard":[[{"text":"Открыть @Stickers","url":"https://t.me/Stickers"}]]})

    def reap_exports(self):
        for user,(chat,stamp,job) in list(self.exports.items()):
            if not job.done():
                continue
            del self.exports[user]
            try:
                job.result()
                state=self.states.get(str(user))
                if state and state.get("stamp")==stamp:
                    state["zip_sent_stamp"]=stamp
                    self.save()
            except Exception as error:
                logging.error("Could not export sticker files: %s",error)
                self.send(chat,"ZIP не отправился. Повтори /zip.")

    def result_button(self,state):
        return [[self.button(state,"Готовые ссылки","result"),self.button(state,"Скачать ZIP","zip")],
                [self.button(state,"Остановить загрузку","stop")]]

    def request_result(self,chat,user,state,stop=False):
        if not state or not state.get("selected") or "outline" not in state:
            self.send(chat,"Пока нет готового черновика.")
            return
        if stop and user in self.stop_events:
            event=self.stop_events[user]
            if not event.is_set():
                state["step"]="stopping"
                event.set()
                self.save()
                self.send(chat,"Останавливаю дальнейшую загрузку. Верну ссылки на то, что уже есть в Telegram.")
            return
        self.begin_lookup(chat,user,state)

    def begin_lookup(self,chat,user,state):
        if user not in self.lookups:
            job=json.loads(json.dumps(state))
            self.lookups[user]=(chat,state["nonce"],self.pool.submit(self.publisher.ready,job))

    def reap_lookups(self):
        for user,(chat,nonce,job) in list(self.lookups.items()):
            if not job.done():
                continue
            del self.lookups[user]
            state=self.states[str(user)]
            if nonce != state["nonce"]:
                continue
            try:
                links,count,total=job.result()
            except Exception as error:
                logging.error("Could not check the published sets: %s",error)
                self.send(chat,"Не удалось проверить наборы. Попробуй /result ещё раз.")
                continue
            publishing=user in self.jobs
            if not publishing:
                state["published_count"],state["published_total"]=count,total
                self.save()
            rows=[[{"text":label,"url":url}] for label,url in links]
            rows.append([self.button(state,"Скачать ZIP со всеми файлами","zip")])
            if count<total and not publishing and state["step"]=="confirm":
                rows.append([self.button(state,"Догрузить остальное","continue")])
            text=(f"Готовые наборы. Telegram подтвердил {count} из {total} файлов."
                  if links else "Telegram пока не подтвердил ни одного готового набора. Можно скачать все файлы в ZIP.")
            if publishing:
                text+=" Публикация продолжается."
            self.send(chat,text,rows)

    def begin_publish(self,chat,user,state,strategy=None):
        strategy=strategy or state.get("strategy","standard")
        if strategy!=state.get("strategy","standard"):
            state["published_count"]=0
        state["strategy"]=strategy
        total = len(state["selected"]) * (2 if state["format"]=="both" else 1)
        completed = state.get("published_count",0)
        message=self.send(chat,f"Публикация в Telegram. Подтверждено {completed} из {total}.",self.result_button(state))
        message_id=message["message_id"]
        state["step"]="publishing"
        self.save()
        job=json.loads(json.dumps(state))
        def report(current,total):
            self.publication_progress.put((user,current,total,0))
        def report_wait(current,total,seconds):
            self.publication_progress.put((user,current,total,time.time()+seconds))
        cancel=Event()
        self.stop_events[user]=cancel
        future=self.pool.submit(self.publisher.publish,user,job,report,report_wait,cancel)
        self.jobs[user]=(chat,message_id,future)
        self.progress_messages[user]=(0,False)

    def publication_status(self,state):
        count=state.get("published_count",0)
        total=state.get("published_total",len(state["selected"])*(2 if state["format"]=="both" else 1))
        remaining=max(0,int(state.get("retry_until",0)-time.time()+.999))
        text=f"Telegram подтвердил {count} из {total} файлов."
        if state["step"]=="stopping":
            return text+" Останавливаю загрузку."
        if remaining:
            next_step="Загрузка продолжится автоматически." if state["step"]=="publishing" else "После паузы можно продолжить."
            return text+f" Пауза Telegram — около {remaining} сек. {next_step}"
        if state["step"]=="publishing":
            return text+" Публикация продолжается."
        return text

    def reap_jobs(self):
        changed=set()
        while True:
            try:
                user,current,total,retry_until=self.publication_progress.get_nowait()
            except Empty:
                break
            state=self.states[str(user)]
            state["published_count"],state["published_total"]=current,total
            state["retry_until"]=retry_until
            changed.add(user)
        if changed:
            self.save()
        for user in changed:
            if user not in self.jobs:
                continue
            state=self.states[str(user)]
            chat,message_id,_=self.jobs[user]
            previous,was_waiting=self.progress_messages[user]
            waiting=state["retry_until"]>time.time()
            if waiting and state["step"]=="publishing":
                self.begin_export(chat,user,state,automatic=True)
            now=time.monotonic()
            if now-previous>=8 or waiting!=was_waiting or state["published_count"]==state["published_total"]:
                self.progress_messages[user]=(now,waiting)
                try:
                    self.api.call("editMessageText",chat_id=chat,message_id=message_id,
                                  text=self.publication_status(state),
                                  reply_markup={"inline_keyboard":self.result_button(state)})
                except TelegramError:
                    pass
        for user,(chat,_,job) in list(self.jobs.items()):
            if not job.done():
                continue
            del self.jobs[user]
            self.progress_messages.pop(user,None)
            cancel=self.stop_events.pop(user)
            state=self.states[str(user)]
            if cancel.is_set():
                try:
                    job.result()
                except PublishStopped:
                    pass
                except Exception as error:
                    logging.error("Publication ended while stopping: %s",error)
                state["step"]="confirm"
                self.save()
                self.begin_lookup(chat,user,state)
                continue
            try:
                links,static=job.result()
            except Exception as error:
                logging.error("Pack publication failed: %s",error)
                state["step"]="confirm"
                self.save()
                reason="Публикация прервалась."
                if isinstance(error,TelegramError) and error.code==429:
                    reason=f"Telegram просит подождать ещё {error.retry_after} сек."
                completed=state.get("published_count",0)
                self.send(chat,f"{reason} Подтверждено файлов: {completed}. Нажми «Продолжить» после паузы.",[
                    [self.button(state,"Продолжить","continue"),self.button(state,"Начать заново","restart")]])
            else:
                state["step"]="finished"
                self.save()
                text=f"Пак «{state['title']}» готов."
                if static:
                    text+=f" Telegram принял {static} файлов в статичном виде."
                rows=[[{"text":label,"url":url}] for label,url in links]
                rows.append([self.button(state,"Сделать ещё","restart")])
                self.send(chat,text,rows)

    def dispatch(self,update):
        callback=update.get("callback_query")
        message=callback.get("message",{}) if callback else update.get("message",{})
        if message.get("chat",{}).get("type")!="private":
            return
        chat=message["chat"]["id"]
        user=(callback or message)["from"]["id"]
        state=self.states.get(str(user))
        command=message.get("text","").strip().split("@")[0] if not callback else ""
        if command=="/id":
            self.send(chat,f"Твой Telegram ID: {user}")
            return
        if self.config is not None and not self.config.can_use(user):
            if callback:
                self.acknowledge(callback["id"],"Нет доступа.")
            else:
                self.send(chat,"Бот доступен только пользователям из списка. /id покажет твой ID.")
            return
        try:
            action=""
            if callback and state:
                nonce,_,callback_action=callback.get("data","").partition(":")
                if nonce==state["nonce"]:
                    action=callback_action
            if command=="/stop" or action=="stop":
                if callback:
                    self.acknowledge(callback["id"])
                self.request_result(chat,user,state,stop=True)
                return
            if command=="/result" or action=="result":
                if callback:
                    self.acknowledge(callback["id"])
                self.request_result(chat,user,state)
                return
            if command=="/status":
                self.send(chat,self.publication_status(state) if state and "format" in state and "selected" in state else "Нет активной публикации.")
                return
            if command=="/zip" or action=="zip":
                if callback:
                    self.acknowledge(callback["id"])
                self.begin_export(chat,user,state)
                return
            if user in self.jobs:
                if callback:
                    self.acknowledge(callback["id"],"Публикация ещё идёт.")
                return
            if callback:
                self.callback(callback,chat,user,state)
            elif message.get("text","").strip():
                self.text(chat,user,state,message["text"].strip())
            self.save()
        except ValueError as error:
            self.send(chat,str(error))

    def shutdown(self):
        for event in self.stop_events.values():
            event.set()
        self.pool.shutdown(wait=False,cancel_futures=True)
        self.export_pool.shutdown(wait=False,cancel_futures=True)

    def run(self):
        while True:
            try:
                self.reap_jobs()
                self.reap_exports()
                self.reap_lookups()
                timeout=2 if self.jobs or self.exports or self.lookups else 10
                updates=self.api.call("getUpdates",offset=self.offset,timeout=timeout,
                                      allowed_updates=["message","callback_query"])
                for update in updates:
                    try:
                        self.dispatch(update)
                    except Exception as error:
                        logging.error("Could not handle Telegram update: %s",error)
                    self.offset=update["update_id"]+1
            except TelegramError as error:
                logging.warning("Telegram API %d: %s",error.code,error)
                if error.code in (401,409):
                    raise
                time.sleep(3)

def main():
    parser=argparse.ArgumentParser(description="Telegram-бот для кастомных эмодзи и стикеров.")
    parser.add_argument("--preview",type=Path,help="Сохранить первую страницу без Telegram.")
    parser.add_argument("--catalog",type=Path,default=DATA/"templates.zip")
    parser.add_argument("--state",type=Path,
                        default=Path(os.environ.get("EMOJI_BOT_STATE",Path(__file__).with_name("state")/"drafts.json")))
    parser.add_argument("--config",type=Path,
                        default=Path(os.environ.get("EMOJI_BOT_CONFIG",Path(__file__).with_name("config.json"))))
    args=parser.parse_args()
    try:
        catalog=Catalog(args.catalog)
    except FileNotFoundError as error:
        parser.exit(2,f"Missing data file: {error.filename}. Deploy data/templates.zip and data/Oswald.ttf.\n")
    except (BadZipFile,KeyError) as error:
        parser.exit(2,f"Invalid template catalog: {args.catalog}. Re-upload the supplied templates.zip.\n")
    if args.preview:
        extension=args.preview.suffix.lower()
        if extension==".mp4":
            _,data,mime=catalog.grid_media(0)
            if mime!="video/mp4":
                parser.error("В этом каталоге нет готового MP4. Укажи путь с расширением .gif.")
        elif extension==".gif":
            data=catalog.grid_animation(catalog.order,0)
        else:
            data=catalog.grid(catalog.order,0)
        args.preview.write_bytes(data)
        return
    try:
        config=read_config(args.config)
    except ValueError as error:
        parser.exit(2,str(error)+"\n")
    token=config.bot_token or os.environ.get("TELEGRAM_BOT_TOKEN","").strip()
    if not token:
        parser.exit(2,"Paste the BotFather token into bot_token in config.json.\n")
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    bot=None
    try:
        bot=Bot(Telegram(token),catalog,args.state,config)
        print("Бот запущен.",flush=True)
        bot.run()
    except KeyboardInterrupt:
        pass
    except (ValueError,TelegramError) as error:
        parser.exit(2,str(error)+"\n")
    finally:
        if bot is not None:
            bot.shutdown()

if __name__=="__main__":
    main()


