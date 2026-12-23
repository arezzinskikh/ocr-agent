from PIL import Image, ImageDraw, ImageFont
W,H=860,560
img=Image.new("RGB",(W,H),"white"); d=ImageDraw.Draw(img)
R="/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"; B="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
f=lambda p,s:ImageFont.truetype(p,s,layout_engine=ImageFont.Layout.RAQM)
def t(txt,right=None,left=None,y=0,s=15,b=False,fill=(20,20,20)):
    ft=f(B if b else R,s); w=d.textlength(txt,font=ft)
    x=right-w if right is not None else left
    d.text((x,y),txt,font=ft,fill=fill)
d.rectangle([37,18,818,22],fill=(0,98,148))
t("לכבוד: חברת לקוח לדוגמה בע\"מ",right=818,y=36); t("01/12/2026",left=38,y=36)
t("שד הדוגמה 21, תל אביב",right=818,y=56); t("לתשלום עד 31/01/2027",left=38,y=56)
t("ח.ע/ת.ז 513467191",right=818,y=76); t("טלפון 0500000000",right=818,y=96); t("הקצאה מספר 336335436",right=818,y=116)
d.rectangle([37,184,818,222],fill=(0,98,148)); t("שעות כ\"א",right=806,y=194,b=True,fill="white")
d.rectangle([37,224,818,260],fill=(240,240,240))
for txt,r in [("מק\"ט",810),("כמות",695),("פירוט",618),("מחיר",284),("סה\"כ",166)]: t(txt,right=r,y=236,b=True)
rows=[("R&D-Cons-B","1","קורל סטון - בודקת תוכנה","₪24,583.00","₪24,583.00"),
      ("R&D-Cons-B","1","גיא עפרי - מפתח Fullstack","₪50,500.00","₪50,500.00"),
      ("R&D-Cons-H","90","שעות ייעוץ ופיתוח תוכנה - אלכס רזינסקיך","₪400.00","₪36,000.00")]
y=263
for i,(a,q,desc,p,tot) in enumerate(rows):
    d.rectangle([37,y,818,y+38],fill=(240,240,240))
    t(a,right=810,y=y+10); t(q,right=692,y=y+10); t(desc,right=618,y=y+10); t(p,left=205,y=y+10); t(tot,left=78,y=y+10); y+=41
d.rectangle([37,y,818,y+38],fill=(240,240,240)); t("סה\"כ",right=284,y=y+10); t("₪111,083.00",left=78,y=y+10); y+=41
t("מע\"מ 18%",right=284,y=y+14); t("₪19,994.94",left=88,y=y+14)
d.rectangle([37,y+42,162,y+78],fill=(0,98,148)); t("₪131,077.94",left=44,y=y+52,b=True,fill="white")
d.rectangle([164,y+42,292,y+78],fill=(240,240,240)); t("סה\"כ לתשלום",right=284,y=y+52,b=True,fill=(0,98,148))
t("בנק 11, סניף 54, מס' חשבון 187958620, מוטב: חברה לדוגמה בע\"מ",right=818,y=y+62)
t("תשלום עבור: 11-2026",right=818,y=y+150)
img.save("invoice_like.png")
