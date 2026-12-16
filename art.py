import copy
from contextlib import ExitStack
import functools
import gzip
import io
import json
import os
from pathlib import Path
import zipfile

import numpy as np
from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont
from PIL import Image, ImageDraw, ImageFont
from rlottie_python import LottieAnimation

ROOT = Path(__file__).parent
DATA = Path(os.environ.get("EMOJI_BOT_DATA_DIR",ROOT/"data")).expanduser()

def at(value, path):
    for key in path:
        value = value[key]
    return value

def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value,list):
        for child in value:
            yield from walk(child)

def prop(value):
    return {"a":0,"k":value}

class Font:
    def __init__(self, path):
        font = TTFont(path)
        if "fvar" in font:
            font = instantiateVariableFont(font, {"wght":700})
        self.glyphs, self.cmap = font.getGlyphSet(), font.getBestCmap()

    def check(self, text):
        if not 1 <= len(text) <= 32 or not any(c.isalnum() for c in text):
            raise ValueError("Введите от 1 до 32 символов, включая букву или цифру.")
        if any(ord(c) not in self.cmap for c in text):
            raise ValueError("Шрифт поддерживает кириллицу, латиницу, цифры и обычные знаки.")

    @functools.lru_cache(maxsize=256)
    def word(self, text):
        self.check(text)
        from fontTools.pens.basePen import BasePen

        class VectorPen(BasePen):
            def __init__(self, glyphs):
                super().__init__(glyphs)
                self.contours = []

            def _moveTo(self, point):
                self.v, self.i, self.o = [point], [(0,0)], [(0,0)]

            def _lineTo(self, point):
                self._curveToOne(self.v[-1], point, point)

            def _curveToOne(self, first, second, point):
                self.o[-1] = tuple(a-b for a,b in zip(first,self.v[-1]))
                self.v.append(point)
                self.i.append(tuple(a-b for a,b in zip(second,point)))
                self.o.append((0,0))

            def _closePath(self):
                if self.v[-1] == self.v[0]:
                    self.v.pop()
                    self.i[0] = self.i.pop()
                    self.o.pop()
                if len(self.v) > 1:
                    self.contours.append({"v":self.v,"i":self.i,"o":self.o,"c":True})

            _endPath = _closePath

        offset = 0
        result = []
        for character in text:
            glyph = self.glyphs[self.cmap[ord(character)]]
            pen = VectorPen(self.glyphs)
            glyph.draw(pen)
            transform = np.array([[1.,0.,offset],[0.,-1.,0.],[0.,0.,1.]])
            if pen.contours:
                result.append(apply_matrix(pen.contours,transform))
            offset += glyph.width
        if not result:
            raise ValueError("Надпись должна содержать видимые символы.")
        return result

def apply_matrix(shapes, matrix):
    return [
        {"c":True, **{
            key: (np.asarray(shape[key]) @ matrix[:2,:2].T
                  + (matrix[:2,2] if key=="v" else 0)).round(3).tolist()
            for key in ("v","i","o")}}
        for shape in shapes
    ]

def install_text(document, slot, glyphs, ink, layout=(1.,0.,0.)):
    group = at(document,slot["path"])
    flattened = [shape for glyph in glyphs for shape in glyph]
    points = np.concatenate([s["v"] for s in flattened])
    low, high = points.min(axis=0), points.max(axis=0)
    left, right = np.asarray(slot["box"])
    fit, shift_x, shift_y=layout
    bounds=right-left
    center=(left+right)/2+bounds*[shift_x,shift_y]
    padding = .92 if slot["role"] == "nickname" else 1.
    scale = min(bounds * (padding*fit) / np.maximum(high-low, 1e-6))
    matrix = np.diag([scale, scale, 1.])
    matrix[:2,2] = center - (low+high)*scale/2
    if slot["role"] == "handle" or slot.get("align") == "left":
        matrix[0,2] = left[0] - low[0]*scale

    def assign(target, shapes):
        has_fill = False
        for paint in walk(target["it"]):
            if paint.get("ty") in ("fl","gf","st","gs"):
                set_color(paint,ink)
                has_fill |= paint["ty"] in ("fl","gf")
        if not has_fill and not any(node.get("ty")=="gr" for node in target["it"]):
            target["it"].insert(-1,{"ty":"fl","c":prop(ink),"o":prop(100),"r":1})
        target["it"][:0] = [{"ty":"sh","ks":prop(shape)} for shape in shapes]

    targets=slot["targets"]
    if not targets:
        assign(group,apply_matrix(flattened,matrix))
        return
    bins=[[] for _ in targets]
    for index,glyph in enumerate(glyphs):
        bins[index*len(targets)//len(glyphs)].extend(glyph)
    for target,shapes in zip(targets,bins):
        if not shapes:
            continue
        local = np.linalg.inv(np.asarray(target["matrix"])) @ matrix
        assign(group["it"][target["index"]],apply_matrix(shapes,local))

def components(paint):
    if paint["ty"] in ("fl","st"):
        spec=paint.get("c",{})
        count=1
    else:
        spec=paint["g"]["k"]
        count=paint["g"]["p"]
    if "k" not in spec:
        return
    sequences=[spec["k"]] if not spec.get("a") else [
        keyframe[key] for keyframe in spec["k"] for key in ("s","e") if key in keyframe]
    for values in sequences:
        if len(values)==1 and isinstance(values[0],list):
            values=values[0]
        if paint["ty"] in ("fl","st"):
            if len(values)>=3:
                yield values,0
        else:
            for n in range(count):
                yield values,n*4+1

def set_color(paint, color):
    for values,index in components(paint):
        values[index:index+3]=color

def artwork_layers(doc):
    for path, composition in [((),doc)]+[(("assets",i),asset) for i,asset in enumerate(doc.get("assets",[]))]:
        for index,layer in enumerate(composition.get("layers",[])):
            if not layer.get("td"):
                yield (*path,"layers",index,"shapes"),layer.get("shapes",[])

def walk_paths(value, path=()):
    if isinstance(value,dict):
        yield path,value
        for key,child in value.items():
            yield from walk_paths(child,(*path,key))
    elif isinstance(value,list):
        for index,child in enumerate(value):
            yield from walk_paths(child,(*path,index))

def reduce_stroke_width(paint, factor):
    width=paint.get("w",{})
    if width.get("a")==0 and isinstance(width.get("k"),(int,float)):
        width["k"]=round(width["k"]*factor,4)
    elif width.get("a")==1:
        for frame in width.get("k",[]):
            for key in ("s","e"):
                values=frame.get(key)
                if isinstance(values,list):
                    frame[key]=[round(value*factor,4) for value in values]

def style_art(doc, fill, outline, main_fills=frozenset(), broad_fills=frozenset()):
    if fill is None and outline in (None,"keep"):
        return
    white_fill=fill is not None and min(fill)>.93
    for root,shapes in artwork_layers(doc):
        for path,paint in walk_paths(shapes,root):
            kind=paint.get("ty")
            if kind in ("st","gs") and outline not in (None,"keep"):
                if outline=="none":
                    paint["o"]=prop(0)
                else:
                    set_color(paint,outline)
            if kind not in ("fl","gf") or fill is None:
                continue
            for numbers,index in components(paint):
                rgb=numbers[index:index+3]
                brightness=sum(rgb)/3
                main=path in main_fills or (white_fill and path in broad_fills and brightness>=.38)
                if main:
                    strength=1 if kind=="fl" else .85+.15*brightness
                elif not main_fills and not broad_fills:
                    strength=.66+.34*brightness
                elif white_fill and brightness>.60:
                    strength=.88+.12*brightness
                else:
                    strength=.24+.76*brightness
                numbers[index:index+3]=[round(c*strength,4) for c in fill]


WHITE_DETAIL_BRANCHES={
    "11": [("layers",0,"shapes",0),("layers",1,"shapes",0,"it",3)],
    "193": [("layers",7,"shapes",0)],
    "194": [("layers",0,"shapes",0),("layers",1,"shapes",0)],
}

CAPTION_LAYOUTS={
    "108": (.87, .01, .04),
    "122": (.78, .27, .02),
    "145": (.72, 0., .72),
}

PUPIL_FILLS={
    ("layers",11,"shapes",0,"it",0,"it",0,"it",2,"it",1,"it",1),
    ("layers",11,"shapes",0,"it",0,"it",0,"it",4,"it",1,"it",1),
}

def restore_white_details(key, doc):
    for branch in WHITE_DETAIL_BRANCHES.get(key,[]):
        try:
            group=at(doc,branch)
        except (KeyError,IndexError,TypeError):
            continue
        for paint in walk(group):
            if paint.get("ty") in ("fl","gf"):
                set_color(paint,[.97,.97,.98])
    if key=="54":
        for i in (0,1):
            try:
                paint=at(doc,("assets",0,"layers",1,"shapes",0,"it",i,"it",0,"it",1))
            except (KeyError,IndexError,TypeError):
                continue
            if paint.get("ty") in ("st","gs"):
                set_color(paint,[.57,.60,.65])
                reduce_stroke_width(paint,.52)

PROBE_SIZE=72

def animation_frames(doc):
    return LottieAnimation.from_data(json.dumps(doc,separators=(",",":")))

def detect_profile(doc, entry, font):
    marker=copy.deepcopy(doc)
    for slot in entry["slots"]:
        if slot["role"]=="nickname":
            install_text(marker,slot,font.word("MMMM"),[1.,0.,.92])
    indexed=copy.deepcopy(doc)
    paths=[]
    kinds=[]
    for root,shapes in artwork_layers(indexed):
        for path,paint in walk_paths(shapes,root):
            kind=paint.get("ty")
            if kind not in ("fl","gf","st","gs"):
                continue
            i=len(paths)
            if i>=14**3:
                break
            c=np.array([17,19,23])+16*np.array([i%14,(i//14)%14,i//196])
            paths.append(path)
            kinds.append(kind)
            paint["ty"]="st" if kind in ("st","gs") else "fl"
            paint["c"]=prop((c/255.).tolist())
    counts=np.zeros(len(paths),dtype=float)
    covering=np.zeros(len(paths),dtype=float)
    core_pixels=np.zeros(len(paths),dtype=float)
    paint_pixels=np.zeros(len(paths),dtype=float)
    with animation_frames(doc) as blank,animation_frames(marker) as marked,animation_frames(indexed) as tagged:
        last=blank.lottie_animation_get_totalframe()-1
        samples=sorted(set([min(last,entry["frame"]),*(round(i*last/12) for i in range(13))]))
        for f in samples:
            a=np.asarray(blank.render_pillow_frame(f,width=PROBE_SIZE,height=PROBE_SIZE))
            b=np.asarray(marked.render_pillow_frame(f,width=PROBE_SIZE,height=PROBE_SIZE))
            t=np.asarray(tagged.render_pillow_frame(f,width=PROBE_SIZE,height=PROBE_SIZE))
            alpha=a[:,:,3]>170
            diff=np.max(np.abs(b.astype(np.int16)-a),axis=2)>52
            base=t[:,:,:3].astype(int)-np.array([17,19,23])
            codes=np.rint(base/16).astype(int)
            ids=(codes@[1,14,196])
            exact=((abs(base-codes*16)<=2).all(axis=2)&(codes>=0).all(axis=2)
                   &(codes<14).all(axis=2)&(ids<len(paths))&(t[:,:,3]>220))
            if paths and np.any(exact):
                size=max(1,int(alpha.sum()))
                pixels=np.bincount(ids[exact],minlength=len(paths))
                paint_pixels=np.maximum(paint_pixels,pixels)
                counts=np.maximum(counts,pixels/size)
                clean_ids=np.where(exact,ids,-1)
                core=exact.copy()
                for axis in (0,1):
                    for step in (-1,1):
                        core &= np.roll(clean_ids,step,axis=axis)==clean_ids
                core[:2,:]=False
                core[-2:,:]=False
                core[:,:2]=False
                core[:,-2:]=False
                if np.any(core):
                    core_pixels=np.maximum(core_pixels,np.bincount(ids[core],minlength=len(paths)))
                near=exact&diff
                if np.any(near):
                    part=np.bincount(ids[near],minlength=len(paths))/max(1,int(diff.sum()))
                    covering=np.maximum(covering,part)
    main=frozenset(path for i,path in enumerate(paths) if kinds[i] in ("fl","gf")
                   and (counts[i]>=.105 or (counts[i]>=.035 and covering[i]>=.18)))
    broad_fills=frozenset(path for i,path in enumerate(paths) if kinds[i] in ("fl","gf")
                          and core_pixels[i]>=9 and paint_pixels[i]>=27)
    return main,broad_fills

def normalize_rate(document):
    animation=copy.deepcopy(document)
    factor=60/animation["fr"]
    for node in walk(animation):
        for key in ("ip","op","st"):
            if isinstance(node.get(key),(int,float)):
                node[key]*=factor
        if isinstance(node.get("t"),(int,float)) and "ty" not in node and ("s" in node or "e" in node or "h" in node):
            node["t"]*=factor
    for marker in animation.get("markers",[]):
        for key in ("tm","dr"):
            if isinstance(marker.get(key),(int,float)):
                marker[key]*=factor
    animation["fr"]=60
    return animation

def frame_image(doc, frame, size):
    with LottieAnimation.from_data(json.dumps(doc,separators=(",",":"))) as animation:
        frame=min(frame,animation.lottie_animation_get_totalframe()-1)
        return animation.render_pillow_frame(frame,width=size,height=size)

class Catalog:
    def __init__(self, path=None):
        self.path=Path(path) if path is not None else DATA/"templates.zip"
        adjacent_font=self.path.with_name("Oswald.ttf")
        self.font_path=adjacent_font if adjacent_font.is_file() else DATA/"Oswald.ttf"
        with zipfile.ZipFile(self.path) as archive:
            self.entries=json.loads(archive.read("index.json"))
            self.order=tuple(sorted(self.entries,key=lambda key:
                                    (0,int(key),key) if key.isdecimal() else (1,0,key)))
            self._raw={key:archive.read(f"{key}.tgs") for key in self.entries}
            self._profiles=json.loads(archive.read("paint_profiles.json")) if "paint_profiles.json" in archive.namelist() else {}
            self._page_videos={}
            for page in range((len(self.order)+29)//30):
                name=f"pages/{page+1}.mp4"
                if name in archive.namelist():
                    self._page_videos[page]=archive.read(name)
        self.font=Font(self.font_path)

    def blank(self, key):
        doc=json.loads(gzip.decompress(self._raw[key]))
        if key=="122":
            cross, circle=doc["layers"]
            circle["w"]=740
            parent=max(cross["ind"],circle["ind"])+1
            cross["parent"]=circle["parent"]=parent
            doc["layers"].append({"ddd":0,"ind":parent,"ty":3,"sr":1,
                "ks":{field:prop(value) for field,value in
                      {"a":[0,0,0],"p":[4,65,0],"s":[74,74,100],"r":0,"o":100}.items()},
                "ip":doc["ip"],"op":doc["op"],"st":0})
        return doc

    @functools.lru_cache(maxsize=400)
    def tile(self, key, size):
        return frame_image(self.blank(key),self.entries[key]["frame"],size)

    @functools.lru_cache(maxsize=256)
    def profile(self, key):
        if key in self._profiles:
            main,broad=self._profiles[key]
            return frozenset(map(tuple,main)),frozenset(map(tuple,broad))
        return detect_profile(self.blank(key),self.entries[key],self.font)

    def render(self, key, design):
        doc=self.blank(key)
        slots=self.entries[key]["slots"]
        fill=design["fill"]
        if fill is None:
            style_art(doc,fill,design["outline"])
        else:
            main,broad_fills=self.profile(key)
            if key=="108":
                main=main-PUPIL_FILLS
                broad_fills=broad_fills-PUPIL_FILLS
            style_art(doc,fill,design["outline"],main,broad_fills)
        white_fill=design["fill"] is not None and min(design["fill"])>.93
        if white_fill:
            restore_white_details(key,doc)
        for slot in slots:
            text=design[slot["role"]]
            install_text(doc,slot,self.font.word(text),design["ink"],CAPTION_LAYOUTS.get(key,(1.,0.,0.)))
        return doc

    def files(self, key, design):
        doc=self.render(key,design)
        animation=doc if doc["fr"]==60 else normalize_rate(doc)
        payload=json.dumps(animation,separators=(",",":")).encode()
        tgs=gzip.compress(payload,compresslevel=6,mtime=0)
        if len(tgs)>65536:
            tgs=gzip.compress(payload,compresslevel=9,mtime=0)
        return doc,tgs

    def grid(self, ordered, page):
        output=io.BytesIO()
        next(self.grid_frames(ordered,page)).save(output,"JPEG",quality=92,optimize=True)
        return output.getvalue()

    @functools.lru_cache(maxsize=7)
    def grid_animation(self, ordered, page):
        reel=list(self.grid_frames(ordered,page,frame_count=60))
        samples=Image.new("RGB",(208,192*6))
        for index in range(6):
            samples.paste(reel[index*10].resize((208,192)),(0,192*index))
        palette=samples.quantize(colors=256)
        reel=[frame.quantize(palette=palette,dither=Image.Dither.NONE) for frame in reel]
        output=io.BytesIO()
        reel[0].save(output,"GIF",save_all=True,append_images=reel[1:],duration=50,loop=0)
        return output.getvalue()

    def grid_media(self, page):
        if page in self._page_videos:
            return f"templates-{page+1}.mp4",self._page_videos[page],"video/mp4"
        return f"templates-{page+1}.gif",self.grid_animation(self.order,page),"image/gif"

    def grid_frames(self, ordered, page, frame_count=1):
        size=150
        tile_size=116
        img=Image.new("RGB",(size*6+40,size*5+104),"#101117")
        draw=ImageDraw.Draw(img)
        font=str(self.font_path)
        heading=ImageFont.truetype(font,34)
        badge=ImageFont.truetype(font,23)
        items=ordered[page*30:page*30+30]
        for j,key in enumerate(ordered):
            x=(j*103+17) % img.width
            y=(j*71+5) % img.height
            tile=self.tile(key,34)
            shape=Image.new("RGBA",tile.size,"black")
            shape.putalpha(tile.getchannel("A").point(lambda x:x*72//255))
            img.paste(shape,(x,y),shape)
        draw.text((20,13),"Выбери шаблоны",font=heading,fill="#F4F7FF")
        draw.text((img.width-22,23),f"{page+1} / {(len(ordered)+29)//30}",anchor="ra",font=badge,fill="#A6D4FF")
        badges=Image.new("RGBA",img.size)
        badge_draw=ImageDraw.Draw(badges)
        coordinates=[]
        for j,key in enumerate(items):
            x,y=20+(j%6)*size,68+(j//6)*size
            draw.rounded_rectangle((x+3,y,x+size-5,y+size-6),radius=15,fill="#20242E",outline="#333C4E",width=1)
            coordinates.append((x+17,y+12))
            badge_draw.rounded_rectangle((x+9,y+113,x+45,y+140),radius=7,fill="#111520")
            badge_draw.text((x+27,y+125),str(page*30+j+1),font=badge,anchor="mm",fill="#F4F7FF")

        def compose(tiles):
            frame=img.copy()
            for tile,(x,y) in zip(tiles,coordinates,strict=True):
                ink=Image.new("RGBA",tile.size,"#A6D4FF")
                ink.putalpha(tile.getchannel("A").point(lambda v:v*60//255))
                frame.paste(ink,(x+1,y+1),ink)
                frame.paste(tile,(x,y),tile)
            frame.paste(badges,(0,0),badges)
            return frame

        if frame_count==1:
            yield compose(self.tile(key,tile_size) for key in items)
            return
        with ExitStack() as stack:
            animations=[]
            for key in items:
                doc=self.blank(key)
                animation=stack.enter_context(animation_frames(doc))
                frames=max(1,animation.lottie_animation_get_totalframe())
                loops=max(1,round(3*doc["fr"]/frames))
                animations.append((animation,frames,loops))
            for tick in range(frame_count):
                yield compose(animation.render_pillow_frame(
                    (tick*frames*loops//frame_count)%frames,width=tile_size,height=tile_size)
                    for animation,frames,loops in animations)

def static_png(doc, frame, size):
    img=frame_image(doc,frame,size)
    result=io.BytesIO()
    img.save(result,"PNG",optimize=True)
    return result.getvalue()


