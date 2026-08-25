# TSUKOMI StudyHub — V1

A Flask + MongoDB educational website for TSUKOMI PADHAYEGA.

## Current features

- Public StudyHub homepage
- Dynamic video pages: `/watch/<slug>`
- Admin login
- Admin video publishing
- Full YouTube URL input (no manual video-ID extraction)
- Automatic YouTube ID extraction
- YouTube IFrame API player
- Autoplay disabled
- Real elapsed playback-time counter
- Pause stops the counter
- Forward seeking does not add the skipped time
- Fixed 2-minute watch requirement
- Notes unlock after required watch time
- Server-side session/heartbeat layer for the unlock flow

## Important limitation

The browser and YouTube player are still involved in playback, so client-side tracking cannot be an unbreakable DRM system. The backend layer reduces simple client-side bypasses, but a determined user can still manipulate a browser. For production, consider protected file delivery or signed/expiring resource URLs.

## Local setup

### 1. Create a virtual environment

Windows:

```bash
python -m venv venv
venv\Scripts\activate
```

macOS/Linux:

```bash
python3 -m venv venv
source venv/bin/activate
```

### 2. Install packages

```bash
pip install -r requirements.txt
```

### 3. Configure MongoDB Atlas

Create a MongoDB Atlas cluster and copy its connection string.

Create `.env` from `.env.example`:

```bash
copy .env.example .env
```

Then fill in:

- MONGO_URI
- DB_NAME
- SECRET_KEY
- ADMIN_USERNAME
- ADMIN_PASSWORD

### 4. Start the app

```bash
python app.py
```

Open:

http://127.0.0.1:5000

Admin:

http://127.0.0.1:5000/admin

## Adding a video

Inside Admin:

1. Enter title.
2. Paste the complete YouTube URL.
3. Paste the notes/PDF URL.
4. Add subject/unit.
5. Publish.

The site creates a dynamic URL such as:

`/watch/coa-unit-3-cache-memory`

No new HTML file is required.

## Next development phases

- Google Analytics + UTM
- Search/filtering
- Better admin UI
- Video analytics dashboard
- Note categories
- Protected/signed PDF delivery
- Deployment
- Custom domain

## YouTube Auto Import

The admin dashboard now includes **Import from YouTube**. Paste a YouTube video URL and StudyHub will fetch available metadata and infer course fields from the title/description.

For full metadata (description, duration, publication date, tags, statistics and the PDF link embedded in the description), configure a YouTube Data API v3 key in `.env`:

```env
YOUTUBE_API_KEY=your_youtube_data_api_key
```

The importer also works without the key using YouTube oEmbed for basic public metadata, but description-based extraction requires the API key.

The official YouTube Data API `videos.list` endpoint exposes `snippet`, `contentDetails`, `statistics`, and related video metadata for public videos. See the Google documentation: https://developers.google.com/youtube/v3/docs/videos/list
