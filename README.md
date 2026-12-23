# OCR רב-לשוני (עברית) עם Ollama

OCR היברידי: Tesseract (פריסה ושורות עבריות בטוחות) + מודל ראייה של Ollama (שורות מעורבות/קשות).

## הרצה
    python3 server.py            # http://127.0.0.1:8765
    python3 -I ocr_app/engine.py samples/test_mixed.png   # שורת פקודה

דרישות: Python 3, tesseract (heb, eng), ImageMagick, Ghostscript (ל-PDF), Ollama עם מודל ראייה (qwen3.5:4b).

## הרצה בקונטיינר (Docker) — יחיד או מרובה-replicas
Ollama עצמו **נשאר על המחשב** (מחוץ לקונטיינר) — ל-Docker ב-macOS אין גישה ל-GPU, אז להריץ את המודלים בתוכו יהיה הרבה יותר איטי. כל השירותים למטה מתחברים אליו דרך `host.docker.internal`.

    docker compose up -d --build                        # replica יחיד לכל שירות
    docker compose up -d --build --scale api=3 --scale worker=4   # scale-out

ארכיטקטורה (ראה "מוכנות ל-production" למטה לפרטים):
- **nginx** — מאזין על 8765, מחלק בקשות בין ה-`api` replicas.
- **api** (stateless) — מקבל בקשות, מכניס עבודות OCR לתור, מגיב לשאלות (עם admission control על Ollama).
- **worker** — מבצע את עבודת ה-OCR בפועל, שלוף מתור ה-Redis. scale את זה בנפרד מ-`api` כדי להגדיל תפוקת OCR.
- **redis** — תור העבודות + pub/sub להעברת progress events בחזרה ל-API.
- נתונים משותפים (ספריית מסמכים, מטמון): SQLite ב-named volume `ocr_data` (לא bind mount — ראה ההערה ב-docker-compose.yml). `.knowledge/` נשאר bind mount רגיל.

- אם ה-UI עולה אבל רשימת המודלים ריקה / "Ollama לא זמין": ודא ש-Ollama על המחשב מאזין לא רק ל-`127.0.0.1` אלא גם לכתובות אחרות - הרץ אותו עם `OLLAMA_HOST=0.0.0.0 ollama serve` (או הגדר את המשתנה הזה לפני הפעלת Ollama.app), אחרת הקונטיינרים לא יראו אותו (בעיקר על Linux; ב-Docker Desktop ל-Mac זה בדרך כלל עובד גם בלי זה).
- לעצור: `docker compose down` (שומר את הנתונים ב-volumes). למחוק גם את הנתונים: `docker compose down -v`.
- שינית קוד? הוסף `--build`.
- בלי Redis זמין (או בהרצה ישירה `python3 server.py` ללא Docker), כל בקשת OCR מעובדת inline באותו תהליך — בדיוק כמו הגרסה המקורית, ללא תלות חדשה.

## מוכנות ל-production ו-scale
- **תור עבודות (Redis + RQ):** `/api/ocr` מכניס job לתור במקום לעבד inline; כל container של `worker.py` שולף ממנו — תפוקת OCR גדלה עם מספר ה-workers, בלי קשר למספר ה-api replicas. אומת בפועל: 6 בקשות OCR מקבילות דרך nginx, עם 2 api + 2 worker replicas, התחלקו 3/3 בין שני ה-workers.
- **אחסון:** `ocr_app/storage.py` — SQLite במקום קובצי JSON שטוחים (`.library/`, `.cache/` הישנים). WAL mode מאפשר קריאה/כתיבה בו-זמנית מכמה containers. מסמכי `.library/` ישנים עוברים migration אוטומטי בעלייה הראשונה.
- **Admission control:** `/api/ask` מוגבל ל-`OLLAMA_MAX_CONCURRENCY` (ברירת מחדל 2) בקשות מקבילות, משותף בין כל ה-api replicas דרך Redis — Ollama עדיין GPU/CPU יחיד, אז עדיף 429 מיידי על פני תור נסתר שמתנפח.
- **בדיקות:** `tests/unit` (לוגיקה טהורה) ו-`tests/e2e` (שרת אמיתי + tesseract/magick/gs אמיתיים; `/api/ask` עם Ollama מדומה; תור ה-Redis נבדק מול `worker.py` אמיתי כתהליך נפרד). הרצה:
      python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
      .venv/bin/python -m pytest
- **מה עדיין לא נפתר:** SQLite (גם ב-WAL, גם ב-named volume) הוא עדיין single-writer-בפועל תחת עומס כבד מאוד ועל כמה מארחים (multi-host); ל-scale גדול באמת (הרבה יותר מכמה replicas על מארח אחד) יש להחליף ל-Postgres.
- **לגבי ה-50 TPS שביקשת:** אפשרי ריאלית רק במצב `fast` (Tesseract בלבד, ~0.2-0.3 שניות למסמך, בלי תלות ב-Ollama) עם מספיק worker replicas על CPU — זה קל ל-scale אופקית. במצבים `balanced`/`accurate`, כל שורה "קשה" במסמך עוברת קריאה למודל הראייה ב-Ollama, שרץ על host אחד עם GPU/CPU יחיד; 50 בקשות-במקביל שם, גם עם admission control שמונע קריסה, פשוט ימתינו בתור — אין דרך לעמוד ב-50 TPS אמיתי במצבים האלה בלי כמה backends נפרדים של Ollama (load balancing בין כמה מכונות GPU), וזה כבר שינוי ארכיטקטורה משמעותי. בקיצור: 50 TPS ב-`fast` — כן; ב-`balanced`/`accurate` — לא בלי להוסיף עוד חומרת GPU.

## API ציבורי (REST, מתועד עם Swagger)
שרת API נפרד (`api_server.py`, FastAPI) שחושף יכולת העלאת מסמך וקבלת הטקסט שחולץ, בנפרד מה-UI הפנימי (`server.py`).

    .venv/bin/python api_server.py create-key --name "customer A"   # מציג את המפתח פעם אחת בלבד
    uvicorn api_server:app --host 0.0.0.0 --port 8000               # או: python3 api_server.py

Swagger UI + OpenAPI schema: `http://localhost:8000/docs` (או `:8766/docs` כשרץ תחת docker-compose, ראה למטה).

**דוגמה לבקשה** (`POST /v1/documents`, multipart/form-data):

    curl http://localhost:8000/v1/documents \
      -H "X-API-Key: <המפתח שקיבלת מ-create-key>" \
      -F "file=@invoice.png" \
      -F "mode=fast"

**דוגמה לתשובה:**

    {
      "document_id": "91858dca9b65c5d8",
      "filename": "invoice.png",
      "seconds": 0.3,
      "cached": false,
      "pages": [{
        "page": 1,
        "text": "חשבונית מס מספר 4521\nתאריך: 12/11/2026\nסה\"כ לתשלום: ₪385,000 כולל מע\"מ",
        "lines": [
          {"text": "חשבונית מס מספר 4521", "conf": 91.3, "source": "tesseract"},
          {"text": "תאריך: 12/11/2026", "conf": 95.0, "source": "tesseract"}
        ]
      }]
    }

שליפה חוזרת של מסמך שכבר הועלה: `GET /v1/documents/{document_id}` (אותו `X-API-Key`).

**ניהול מפתחות:**

    .venv/bin/python api_server.py list-keys
    .venv/bin/python api_server.py revoke-key --name "customer A"

**אבטחה:**
- כל בקשה דורשת `X-API-Key`; המפתח מוצג פעם אחת בלבד ביצירה, ונשמר ב-DB רק כ-hash (SHA-256) — אין דרך לשחזר אותו מה-DB.
- Rate limiting פר-מפתח (`API_MAX_CONCURRENCY_PER_KEY`, ברירת מחדל 3 בקשות מקבילות) — לקוח אחד לא יכול להרעיב את האחרים; חריגה מחזירה `429`.
- קובצי PDF עוברים דרך ghostscript עם `-dSAFER` (חוסם file/pipe operators זדוניים שPDF עוין יכול לנסות). סוג קובץ מאומת לפי סיומת (`415` על סיומת לא נתמכת) וגודל מוגבל ל-50MB (`413`).
- שגיאות פנימיות (500) מוחזרות ללקוח כהודעה גנרית בלבד — הפרטים המלאים נרשמים רק בלוג השרת, כדי לא לדלוף מידע פנימי.
- `ALLOWED_ORIGINS` (משתני סביבה, מופרד בפסיקים) מפעיל CORS אם צריך גישה מדפדפן ישירות.
- **חשוב לפרודקשן אמיתי:** ה-API הזה רץ כ-HTTP רגיל (גם ב-nginx בקונפיגורציה הזו) — יש להעמיד מולו TLS termination (reverse proxy / load balancer עם HTTPS) לפני חשיפה מחוץ לרשת סגורה, אחרת ה-API key עובר בטקסט גלוי ברשת.

**ב-Docker:** `docker-compose.yml` כולל שירות `public-api` נפרד (אותו image, מריץ `uvicorn api_server:app`), חשוף דרך nginx על פורט נפרד — `http://localhost:8766` — כדי שלא יהיה נגיש דרך אותו פורט כמו ה-UI הפנימי (8765). משתף את אותו Redis queue, SQLite storage ו-API-keys table.

## חילוץ שדות מובנה — חבילות סוג-מסמך (`doctypes/`)
בנוסף לטקסט, ה-API יכול להחזיר **שדות מובנים** (מספר חשבונית, סכומים, תאריכים, ח.פ. ועוד) עם ראיות ובדיקות תקינות.

    curl http://localhost:8000/v1/documents -H "X-API-Key: <key>" -F "file=@invoice.png" -F "doc_type=invoice"
    curl http://localhost:8000/v1/doc-types -H "X-API-Key: <key>"          # הסוגים הנתמכים
    curl -X POST http://localhost:8000/v1/documents/<id>/extract -H "X-API-Key: <key>" -F "doc_type=invoice"   # על מסמך שכבר עובד

**איך זה עובד** (`ocr_app/extract.py`): (1) המודל רק *מעתיק* כל ערך כפי שנכתב במסמך (פלט JSON מוגבל-סכמה); (2) קוד דטרמיניסטי ממיר למספר / תאריך ISO / מזהה נקי; (3) **grounding** — כל ערך חייב להימצא בטקסט ה-OCR, אחרת מסומן `grounded: false`; (4) כללי תקינות (סכום = ביניים + מע״מ, ספרת ביקורת של ח.פ./ת.ז., שיעור מע״מ לפי תאריך החשבונית, ועוד); (5) `needs_review` + `review_reasons` מפרטים בדיוק מה דורש בדיקה אנושית. `confidence` הוא היוריסטיקה שקופה, **לא** הסתברות מכוילת — יש לכייל מול benchmark מתויג לפני שמצטטים אותו ללקוח.

**הוספת תחום / סוג מסמך חדש = תיקייה חדשה, בלי שינוי קוד:** `doctypes/<id>/doctype.json` עם `fields` (שם, סוג, תווית בעברית, תיאור), ו-`rules` שנבחרים מהספרייה ב-`ocr_app/validators.py`. הבדיקות (`tests/unit/test_extract.py`) מריצות `lint` על כל חבילה אוטומטית. השדה `status` (`alpha`/`beta`/`stable`) אומר עד כמה החבילה נבדקה על מסמכים אמיתיים — חבילה חדשה מתחילה כ-`alpha`.
חבילות קיימות: `invoice` (beta), `payslip` (alpha).
**לפני שימוש בייצור:** שיעורי המע״מ (בתוך `doctypes/invoice/doctype.json`) יש לאמת מול רשות המסים, ויש להוסיף כלל למספר הקצאה לפי הסף התקף.

## אתר שיווקי דו-לשוני + אזור ניסוי (`site/`)
אתר סטטי בעברית (`/`, RTL) ובאנגלית (`/en/`), בשפה עיצובית שתואמת את אתר החברה (נייבי + כתום). נבנה מ-`site/src/` (תבנית אחת + `he.json`/`en.json`) בלי תלויות:

    python3 site/build.py                      # יוצר site/dist
    CONTACT_EMAIL=you@company.com SITE_URL=https://example.com python3 site/build.py
    python3 -m http.server -d site/dist 8000   # תצוגה מקדימה של החלק הסטטי בלבד

**אזור הניסוי** שולח לקובץ `POST /v1/demo/extract` — נקודת קצה **ללא אימות**, ולכן היא **כבויה כברירת מחדל**. להפעלה: `DEMO_ENABLED=1 docker compose up -d`. האתר זמין אז ב-`http://localhost:8767`.
משתני סביבה (ב-`public-api`): `DEMO_PER_IP_HOUR` (6), `DEMO_DAILY_CAP` (300), `DEMO_MAX_CONCURRENT` (2), `DEMO_MODE` (fast), `DEMO_MODEL`, `DEMO_DOC_TYPES` (invoice,payslip), `TRUST_PROXY`.
מגבלות: 5MB, שני עמודי PDF, זיהוי סוג קובץ לפי תוכן (PNG/JPG/PDF), שום דבר לא נשמר (לא במאגר ולא ב-cache).

**אבטחה — לפני חשיפה לאינטרנט:**
- הריצו את הדמו על מופע **נפרד**, בלי מסמכים אמיתיים, מפתחות או מאגר ידע של לקוחות.
- שימו TLS לפני פורט 8767. אם יש load balancer מעל nginx, הגדירו `real_ip` כדי ש-`$remote_addr` יהיה כתובת הלקוח האמיתית (אחרת כל המבקרים ייספרו כ-IP אחד).
- ה-nginx דורס את `X-Forwarded-For`, ולכן `TRUST_PROXY=1` בטוח רק מאחוריו. אל תחשפו את `public-api` ישירות עם הדגל הזה.
- זה לא נועד להיות הגנה מפני DoS — הגבלות הקצב הן שכבה בסיסית. מומלץ להוסיף CAPTCHA/WAF אם האתר מקבל תנועה אמיתית.

**להחליף לפני עלייה לאוויר:** שם המותג הזמני ("סימן" / Siman) ב-`site/src/*.json`, כתובת הקשר (`CONTACT_EMAIL`, ברירת המחדל `hello@example.com`), ניסוח הפרטיות באזור הניסוי (מומלץ לעבור עליו עם יועץ משפטי), והלוגו. `site/config.js` מאפשר להגדיר `apiBase` (אם ה-API בדומיין אחר) ו-`docsUrl`.

## תפקידים ומאגר ידע
בכרטיס "מסמכים ושאלות" אפשר לבחור תפקיד (חשב/ת שכר, רואה חשבון, עורך/ת דין, אדריכל/ית, מנהל/ת פרויקט בנייה, יועץ/ת מס).
- `roles/<id>.json`: הנחיות התפקיד (instructions) וכפתורי פעולה מהירים (skills). אפשר להוסיף תפקיד חדש בקובץ חדש.
- `knowledge/<id>/*.md`: חומר ידע מובנה לתפקיד (מושגים, רשימות בדיקה). אפשר לערוך ולהוסיף קבצים.
- חומר שנוסף מהממשק (טקסט או מסמך סרוק מהספרייה) נשמר ב-`.knowledge/` ואינו נכנס ל-git.
- בתשובות, ציטוט [1] מפנה למסמך ו-[K1] לידע המקצועי.
החומר המובנה הוא רקע כללי בלבד, ושיעורים ותקרות צריך לאמת מול המקור העדכני.
# ocr-agent
