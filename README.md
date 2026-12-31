# OLX.ro Personal Telegram Alert Bot

Bot Telegram pentru uz personal care monitorizează căutările tale de pe **OLX.ro** la frecvența aleasă de tine și te anunță instant când apare:
- 🆕 **Un anunț nou**
- 📉/📈 **O modificare de preț** (afișată clar: `~~preț vechi~~ → preț nou` + diferența în lei/€ și %)
- 🔄 **Un anunț reactualizat**

Include și **cuvinte excluse** (insensibile la diacritice — ex. `husa` blochează și `husă`), pauză/reluare, verificare manuală `/check`, și funcționează atât **local pe Windows**, cât și **24/7 gratuit, fără card bancar**, pe **Render.com** (cu PostgreSQL gratuit pe **Neon.tech**) sau **Zeabur**.

---

## 1. Creează-ți botul pe Telegram (1 minut)
1. Deschide Telegram și caută **@BotFather**.
2. Trimite `/newbot`, alege un nume (ex. `OLX Alerte Cosmin`) și un username terminat în `bot` (ex. `olx_cosmin_alert_bot`).
3. Copiază **token-ul** primit (`123456789:AA...`).

---

## 2. Testare rapidă local (Windows)
```powershell
cd C:\Users\Cosmin\.gemini\antigravity\scratch\olx-telegram-bot
copy .env.example .env
# Deschide .env și pune TELEGRAM_BOT_TOKEN=...
pip install -r requirements.txt
python main.py
```
Deschide botul pe Telegram și trimite `/start`:
- Îți va afișa ID-ul tău Telegram — pune-l în `.env` la `ALLOWED_USER_ID=...` ca să fii singurul care îl poate accesa.
- Trimite `/add` (sau lipește direct un link de căutare OLX!).

---

## 3. Hosting 24/7 GRATUIT, fără card bancar (Render + Neon + cron-job.org)

> **De ce această combinație?** AWS, Azure, Google Cloud, Oracle, DigitalOcean, Hetzner, Linode și OVH cer toate card bancar chiar și pentru Free Tier. **Render.com**, **Neon.tech** și **cron-job.org** sunt toate 100% gratuite **fără card**.

### Pasul A — Pune proiectul pe GitHub (repo privat)
Creează un repository privat pe GitHub și urcă fișierele din acest folder (`.env` și `*.db` sunt deja ignorate în `.gitignore`).

### Pasul B — Bază de date permanentă gratuită pe Neon.tech (fără card)
*(Render Free șterge discul local la restart; cu Neon, filtrele și istoricul de prețuri rămân salvate permanent!)*
1. Creează cont gratuit pe **https://neon.tech** (cu GitHub, fără card).
2. Creează un proiect nou și copiază **Connection String** (`postgresql://user:pass@ep-....neon.tech/neondb?sslmode=require`).

### Pasul C — Deploy pe Render.com (fără card)
1. Creează cont gratuit pe **https://render.com** (cu GitHub, fără card).
2. Apasă **New + → Web Service** (sau **Blueprint** ca să citească automat `render.yaml`) și selectează repo-ul tău GitHub.
3. Alege planul **Free**, runtime **Python 3**:
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `python main.py`
4. La **Environment Variables**, adaugă:
   - `TELEGRAM_BOT_TOKEN` = token-ul de la @BotFather
   - `ALLOWED_USER_ID` = ID-ul tău Telegram
   - `DATABASE_URL` = link-ul `postgresql://...` de la Neon.tech
5. Apasă **Create Web Service**. În ~2 minute va fi live și îți va da un URL gen `https://olx-telegram-alert-bot.onrender.com`.

### Pasul D — Ține botul treaz 24/7 (fără card)
Render Free adoarme Web Service-urile după 15 minute fără trafic HTTP. Botul expune deja ruta `/health` special pentru asta:
1. Creează cont gratuit pe **https://cron-job.org** (fără card).
2. Creează un Cronjob nou:
   - URL: `https://<numele-tau>.onrender.com/health`
   - Schedule: **Every 10 minutes**
3. Gata! Botul rulează 24/7 gratuit, fără card bancar, și își păstrează filtrele + istoricul prețurilor pe Neon.

### Alternativă fără card: **Zeabur**
1. Creează cont gratuit pe **https://zeabur.com** (cu GitHub, fără card pe Free Plan).
2. Importă repo-ul GitHub (va detecta automat `Dockerfile`).
3. Adaugă aceleași variabile de mediu (`TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_ID`, opțional `DATABASE_URL`).

---

## Comenzi disponibile pe Telegram
- `/add` — adaugă un link de căutare OLX (`www.olx.ro` sau `m.olx.ro`)
- `/list` — vezi și gestionează filtrele (frecvență `1m`–`1h`, cuvinte excluse, actualizări DA/NU, pauză, verificare manuală, ștergere)
- `/check` — verifică imediat toate filtrele active
- `/stats` — statistici (filtre active, anunțuri în istoric, tip bază de date)
- `/clear` — șterge notificările trimise de bot în ultimele 48h
- `/help` — instrucțiuni rapide
