# העלאה ל-Azure ו-CI/CD

## מה עולה ולמה זה זול

```
אינטרנט ──► core  (Container App, scale 0..2)
             ├─ api     אתר + /v1/demo/* בלבד (כל השאר מחזיר 404)
             ├─ worker  OCR (tesseract)
             └─ redis   תור, בתוך אותה רפליקה
                  │  http פנימי
                  ▼
             ollama (Container App על GPU T4 "serverless", scale 0)
                  └─ המודלים נשמרים ב-Azure Files, לא יורדים מחדש בכל התעוררות
```

* כשאף אחד לא משתמש באתר שני ה-Apps יורדים ל-0 ואין חיוב חישוב. נשארים רק ACR (Basic), חשבון אחסון קטן ו-Log Analytics עם תקרה יומית.
* ה-GPU מחויב **לפי שנייה**, ורק בזמן שהוא פועל (בערך 5 דקות אחרי הבקשה האחרונה). אין מכונת GPU קבועה.
* **לא אימתתי מחיר.** אין לי מחיר GPU מהעמוד של Microsoft. לפני שעולים לאוויר: [מחשבון המחירים](https://azure.microsoft.com/pricing/calculator/), "Azure Container Apps", Serverless GPU T4. המשוואה: `עלות GPU ≈ (מספר התעוררויות ביום × ~6 דקות + זמן עיבוד) × תעריף לשעה`.
* מנגנוני הגנה על התקציב:
  * `demoDailyCap` (ברירת מחדל 60 ניתוחים ביום) ו-`demoPerIpHour` (6). ב-Bicep: פרמטרים, `0` = ללא הגבלה.
  * התראת תקציב חודשית (`budgetAmount`, ברירת מחדל 50$) למיילים ב-`BUDGET_EMAILS`, ב-50% / 80% / 100% צפוי. היא **מתריעה** ואינה עוצרת חיוב.
  * עצירת חירום: `az containerapp update -g <rg> -n ocrdemo-core --min-replicas 0 --max-replicas 0`.
* האתר קורא ל-`/v1/demo/warm` כשהדף נפתח, כך שה-GPU מתחיל להתעורר בזמן שהמבקר בוחר קובץ.

## פעם אחת: הכנה

1. **המאגר.** התיקייה עדיין לא ריפו Git. `git init`, commit, ו-push ל-GitHub או ל-GitLab (`.env` כבר ב-`.gitignore`/`.dockerignore`, לא יעלה).
   **GitHub בלבד:** קבצי ה-workflow נמצאים ב-`deploy/github-workflows/` (הכלי שכתב אותם אינו רשאי לכתוב ל-`.github/`). מעתיקים: `mkdir -p .github && cp -r deploy/github-workflows .github/workflows`. ב-GitLab הקובץ `.gitlab-ci.yml` כבר במקום.
2. **Cloud Shell** (portal.azure.com, אייקון `>_`, Bash). מעלים את התיקייה `deploy/` או עושים clone, ואז:
   ```bash
   GIT_PROVIDER=github REPO=my-org/ocr-agent bash deploy/bootstrap.sh     # או GIT_PROVIDER=gitlab REPO=my-group/ocr-agent
   ```
   הסקריפט יוצר קבוצת משאבים, זהות פריסה עם **federated credential** (בלי סיסמה או secret בשום מקום) והרשאות על קבוצת המשאבים הזו בלבד, ומדפיס ערכים.
3. **להכניס את הערכים ל-Git** (`AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_RESOURCE_GROUP`, `AZURE_LOCATION`, ואופציונלית `BUDGET_EMAILS`).
   GitHub: Settings → Environments → `production` → Required reviewers (אתה), כדי שכל פריסה תחכה לאישור שלך.
4. **מכסת GPU.** חשבון Pay-as-you-go אמור לקבל מכסה אוטומטית. אם הפריסה נכשלת על GPU: Azure Portal → Container Apps Environment → Quota → בקשת הגדלה ל-"Managed Environment Consumption T4 GPUs".
5. **אזור.** ברירת המחדל `swedencentral` (יש בו T4). אזורים נוספים: eastus, westus3, australiaeast, francecentral ועוד.

## זרימת העבודה היומיומית

| מה קורה | GitHub | GitLab |
|---|---|---|
| פותחים PR / MR | `ci`: כל הבדיקות (יחידה, אתר, דפדפן אמיתי, full-stack עם nginx/redis/tesseract), בדיקת Bicep ו-shellcheck, בניית שני ה-images והרצת קונטיינר smoke | אותו דבר ב-`tests`, `infra` |
| מיזוג ל-`main` | `deploy`: שוב כל הבדיקות, **המתנה לאישור שלך**, ואז פריסה | אותו דבר, עם כפתור ידני `deploy` |
| הפריסה | תשתית ← בניית images ב-ACR (תג = git SHA) ← what-if ← פריסת האפליקציות ← smoke test שלא קורא למודל (אפס עלות) | זהה |

* ב-PR/MR **אין התחברות ל-Azure ואין עלות**: קוד מ-PR לא מקבל גישה לענן.
* החזרה לאחור: revert של ה-commit ב-`main` ופריסה חוזרת, או `az containerapp revision activate` של גרסה קודמת (נשארות גרסאות ב-ACR לפי SHA).
* אתר/מדיניות חדשה = commit, PR, מיזוג. `site/dist` חייב להיות מעודכן (`python3 site/build.py`), ה-CI בודק.

## מחיקה מלאה

`az group delete -n <rg>` מוחק הכל וחיוב נעצר. (זהות הפריסה ב-Entra נשארת: `az ad app delete --id <AZURE_CLIENT_ID>`.)

## מה לא אומת

* ה-Bicep עובר קומפילציה ו-lint, אבל **לא נפרס** מעולם: אין לי גישה לחשבון Azure שלך. הריצה הראשונה היא האימות האמיתי. `what-if` מופיע לפני כל פריסה, ושם יופיעו שגיאות כמו שם פרופיל ה-GPU (`Consumption-GPU-NC8as-T4`) או אזור שאינו תומך.
* ה-workflows עברו `actionlint`, אך לא רצו ב-GitHub/GitLab.
* בניית ה-Docker לא רצה אצלי (אין daemon). ה-CI מריץ אותה בכל PR.
* זמן ההתעוררות הקר של ה-GPU (משיכת image ~ GB, טעינת מודל) לא נמדד. הבקשה הראשונה אחרי חוסר פעילות עלולה להימשך דקה-שתיים, וה-ingress מוגבל ל-240 שניות.
