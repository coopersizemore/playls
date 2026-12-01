import React, { useRef, useState } from 'react';
import { Alert, Box, Button, LinearProgress, Typography } from '@mui/material';
import { UploadFile } from '@mui/icons-material';
import { api, errorMessage } from '../api';

// Spotify's two exports, each a set of JSON files holding an array of plays. The browser reads
// them and sends only song plays from the last year, in chunks (the server caps a request at
// 5,000 rows).
//
// - Extended streaming history (Streaming_History_Audio_*.json):
//   { ts: "2025-11-28T00:00:12Z", ms_played, spotify_track_uri, master_metadata_track_name,
//     master_metadata_album_artist_name, master_metadata_album_album_name, reason_end, skipped }
//   Podcast and audiobook rows have no track URI and are left out.
// - Account data (StreamingHistory_music_*.json):
//   { endTime: "2025-11-28 00:00", artistName, trackName, msPlayed }
//   endTime is UTC to the minute. There's no URI and no skip flag, so starts shorter than a play
//   (30 s) carry nothing PlayLS can use and are left out, as are local files ("Unknown Track").
//   Several rows can share a minute; each gets a one-second offset in file order, so they stay
//   distinct and importing the same files again matches the same times.
//   (StreamingHistory_podcast_*.json has episodeName instead of trackName and is ignored.)
const CHUNK = 5000;
const YEAR_MS = 365 * 24 * 3600 * 1000;
const PLAY_MIN_MS = 30000; // mirrors listening_logic.PLAY_MIN_MS
const MAX_MS = 24 * 3600 * 1000;

const text = (v, max) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : null);
const msPlayed = (v) => Math.max(0, Math.min(Number(v) || 0, MAX_MS));
const recent = (date) => !Number.isNaN(date.getTime()) && Date.now() - date.getTime() <= YEAR_MS;

const fromExtended = (entry) => {
  const uri = entry.spotify_track_uri;
  if (typeof uri !== 'string' || !/^spotify:track:[A-Za-z0-9]+$/.test(uri)) return null;
  const ts = new Date(entry.ts);
  if (!recent(ts)) return null;
  return {
    ts: ts.toISOString(),
    ms_played: msPlayed(entry.ms_played),
    uri,
    track: text(entry.master_metadata_track_name, 300),
    artist: text(entry.master_metadata_album_artist_name, 500),
    album: text(entry.master_metadata_album_album_name, 300),
    reason_end: text(entry.reason_end, 40),
    skipped: typeof entry.skipped === 'boolean' ? entry.skipped : null,
  };
};

const fromAccountData = (entry, sameMinute) => {
  const track = text(entry.trackName, 300);
  const artist = text(entry.artistName, 500);
  const ms = msPlayed(entry.msPlayed);
  if (!track || !artist || ms < PLAY_MIN_MS) return null;
  if (track === 'Unknown Track' || artist === 'Unknown Artist') return null;
  const m = /^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})$/.exec(String(entry.endTime || '').trim());
  if (!m) return null;
  const minute = `${m[1]}T${m[2]}`;
  const ts = new Date(`${minute}:00Z`);
  if (!recent(ts)) return null;
  const n = sameMinute.get(minute) || 0;
  sameMinute.set(minute, n + 1);
  return { ts: new Date(ts.getTime() + n * 1000).toISOString(), ms_played: ms, track, artist };
};

// Which export a file comes from, by its first row's fields
const formatOf = (entries) => {
  const first = entries.find((e) => e && typeof e === 'object');
  if (!first) return null;
  if ('ts' in first && ('spotify_track_uri' in first || 'ms_played' in first)) return 'extended';
  if ('endTime' in first && 'msPlayed' in first) return 'trackName' in first ? 'account' : 'other';
  return null;
};

const ListeningImport = ({ onDone }) => {
  const input = useRef(null);
  const [progress, setProgress] = useState(null); // 0..100 while sending
  const [result, setResult] = useState(null);
  const [error, setError] = useState('');

  const importFiles = async (files) => {
    setError('');
    setResult(null);
    let rows = [];
    const sameMinute = new Map();
    // Same order every time, so account-data offsets within a minute repeat on a re-import
    const ordered = [...files].sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
    try {
      for (const file of ordered) {
        const entries = JSON.parse(await file.text());
        if (!Array.isArray(entries)) throw new Error('not a list');
        const format = formatOf(entries);
        if (format === 'other') continue; // a podcast history file: nothing to import
        if (format === null) throw new Error('unknown format');
        const parse = format === 'extended'
          ? (e) => (e && typeof e === 'object' ? fromExtended(e) : null)
          : (e) => (e && typeof e === 'object' ? fromAccountData(e, sameMinute) : null);
        for (const entry of entries) {
          const row = parse(entry);
          if (row) rows.push(row);
        }
      }
    } catch (e) {
      setError("Those files don't look like a Spotify streaming history export "
        + '(StreamingHistory_music_….json or Streaming_History_Audio_….json).');
      return;
    }
    if (rows.length === 0) {
      setError('No song plays from the last year were found in those files.');
      return;
    }
    const totals = { added: 0, duplicates: 0 };
    setProgress(0);
    try {
      for (let i = 0; i < rows.length; i += CHUNK) {
        const res = await api.importListening(rows.slice(i, i + CHUNK));
        totals.added += res.added;
        totals.duplicates += res.duplicates;
        setProgress(Math.round((100 * Math.min(rows.length, i + CHUNK)) / rows.length));
      }
      setResult(totals);
      onDone?.();
    } catch (e) {
      setError(errorMessage(e, 'The import stopped partway. Running it again picks up where it left off.'));
    } finally {
      setProgress(null);
    }
  };

  return (
    <Box mt={1}>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
        For a fuller picture, download your data from Spotify's account privacy settings, then choose its
        streaming history files here. "Account data" (StreamingHistory_music files) arrives within days.
        "Extended streaming history" (Streaming_History_Audio files) can take a few weeks, but also shows
        which songs you skipped. PlayLS keeps the last year.
      </Typography>
      <input ref={input} type="file" accept=".json,application/json" multiple hidden
        onChange={(e) => { const files = [...e.target.files]; e.target.value = ''; if (files.length) importFiles(files); }} />
      <Button variant="outlined" startIcon={<UploadFile />} disabled={progress !== null}
        onClick={() => input.current?.click()}>
        Choose files
      </Button>
      {progress !== null && <LinearProgress variant="determinate" value={progress} sx={{ mt: 1.5 }} />}
      {result && (
        <Alert severity="success" sx={{ mt: 1.5 }}>
          Added {result.added.toLocaleString()} plays
          {result.duplicates > 0 && ` (${result.duplicates.toLocaleString()} were already saved)`}.
        </Alert>
      )}
      {error && <Alert severity="error" sx={{ mt: 1.5 }}>{error}</Alert>}
    </Box>
  );
};

export default ListeningImport;
