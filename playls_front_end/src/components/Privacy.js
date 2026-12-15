import React from 'react';
import { Link as RouterLink } from 'react-router-dom';
import { Box, Container, Link, Typography } from '@mui/material';
import { Wordmark } from './Layout';

// Public: shown before signup (Login links here), so it doesn't use the signed-in chrome.
// Keep it in step with what the back end stores (docs/DESIGN.md, docs/MONITORING_PLAN.md).
const UPDATED = 'December 15, 2026';
const CONTACT_URL = 'https://github.com/coopersizemore/playls/issues';

const Section = ({ title, children }) => (
  <Box component="section" mt={4}>
    <Typography variant="h6" component="h2" gutterBottom>{title}</Typography>
    {children}
  </Box>
);

const P = ({ children }) => <Typography variant="body1" paragraph>{children}</Typography>;

const Items = ({ children }) => (
  <Box component="ul" sx={{ pl: 3, mt: 0, mb: 2, '& li': { mb: 1 } }}>
    {React.Children.map(children, (c) => <Typography component="li" variant="body1">{c}</Typography>)}
  </Box>
);

const External = ({ href, children }) => (
  <Link href={href} target="_blank" rel="noopener noreferrer">{children}</Link>
);

const Privacy = () => (
  <Box sx={{ minHeight: '100vh', bgcolor: 'background.default' }}>
    <Container maxWidth="md" sx={{ pb: 8 }}>
      <Box py={1.5}>
        <Typography component={RouterLink} to="/" variant="h6"
          sx={{ color: 'text.primary', textDecoration: 'none', fontWeight: 700, letterSpacing: '0.04em' }}>
          <Wordmark />
        </Typography>
      </Box>

      <Typography variant="h4" component="h1" mt={2} gutterBottom>Privacy policy</Typography>
      <Typography variant="body2" color="text.secondary">Last updated {UPDATED}</Typography>

      <Section title="Who runs PlayLS">
        <P>
          PlayLS is a personal, non-commercial project run by one developer. It isn't made by, endorsed by
          or affiliated with Spotify. It helps you review and refresh Spotify playlists you own. PlayLS
          doesn't sell your data, show ads or share your data with advertisers.
        </P>
      </Section>

      <Section title="What PlayLS gets from Spotify">
        <P>When you log in with Spotify, you choose to let PlayLS:</P>
        <Items>
          <>See your Spotify user ID and display name.</>
          <>Read your playlists, and change and create playlists you own or collaborate on. PlayLS only
            changes playlists you've set up as rotations, and only when you remove or add songs, or when an
            auto rotation turns over.</>
          <>Read your top tracks and artists, your recently played tracks and your Liked Songs. These are used
            for listening stats and to suggest songs when you restock.</>
          <>Change your Liked Songs, but only if you rotate your Liked Songs. Removing a song there unlikes it,
            and adding one likes it.</>
        </Items>
        <P>
          PlayLS never sees your Spotify password. It stores the access tokens Spotify gives it, encrypted, so
          it can work with your playlists when you're not in the app (auto rotations turn over once a day).
        </P>
      </Section>

      <Section title="What PlayLS stores">
        <Items>
          <><strong>Your account:</strong> your Spotify user ID, display name, the permissions you granted,
            the encrypted tokens and your settings.</>
          <><strong>Your rotations:</strong> the playlists you wrap, the songs in them (track IDs, titles,
            artists, album names, artwork links, when each was added), and your review history (keeps, skips
            and removals, and when).</>
          <><strong>Restocking:</strong> songs you added, passed on or blocked, and a short-lived cache of
            suggestions.</>
          <><strong>Listening history</strong> (on by default; you can turn it off in Settings): the songs you
            played and when, captured from Spotify's recently played list when you open PlayLS and once a day,
            plus your current top tracks. If you import a streaming history file from Spotify, its plays are
            stored too. Plays are deleted after one year.</>
          <><strong>Usage data</strong> (only if you opt in): how you use reviews and restocks, such as how long
            decisions take and what you choose, but not which songs. It's only shown combined with other
            users' data, and it's deleted after 6 months.</>
          <><strong>Performance data:</strong> for every request, the page area, response time and status, with
            no account or IP address attached. It's deleted after 6 months. The hosting provider also keeps
            short-lived request logs.</>
        </Items>
        <P>
          PlayLS uses this data only to run the app for you: working out which songs are due, showing your
          history and stats, and suggesting songs. It isn't used to train machine learning or AI models.
        </P>
      </Section>

      <Section title="The demo">
        <P>
          The demo doesn't use a Spotify account. It creates a temporary account with sample data, which is
          deleted after 24 hours or when you end the demo. To limit how many demos one person can start,
          PlayLS keeps a one-way hash of your IP address with the demo account, never the address itself.
        </P>
      </Section>

      <Section title="Cookies and browser storage">
        <Items>
          <>A login cookie (<code>playls_session</code>, or <code>playls_demo_session</code> for the demo) that
            keeps you signed in for up to 7 days. It can't be read by scripts.</>
          <>A short-lived cookie used during Spotify login to protect against forged logins.</>
          <>Your browser's local storage holds display preferences, such as dark mode, song sorting and
            whether you've seen the help guide.</>
        </Items>
        <P>PlayLS doesn't use advertising or tracking cookies.</P>
      </Section>

      <Section title="Who else handles your data">
        <Items>
          <><External href="https://www.spotify.com/legal/privacy-policy/">Spotify</External>, which provides
            your playlists and listening data. The Review screen embeds Spotify's player, and Spotify may set
            its own cookies there.</>
          <><External href="https://supabase.com/privacy">Supabase</External> hosts the database.</>
          <><External href="https://vercel.com/legal/privacy-policy">Vercel</External> hosts the app.</>
          <><External href="https://policies.google.com/privacy">Google Fonts</External> serves the app's
            fonts, so your browser asks Google's servers for them.</>
        </Items>
        <P>
          Data is encrypted in transit, and the Spotify tokens are also encrypted in the database. These
          providers process data only to provide their services to PlayLS.
        </P>
      </Section>

      <Section title="Your choices">
        <Items>
          <><strong>Turn off listening history</strong> in Settings → Listening. This deletes the stored plays
            and top tracks right away.</>
          <><strong>Turn off usage data</strong> in Settings → Privacy. This deletes what was recorded.</>
          <><strong>Delete your account</strong> in Settings. This immediately deletes your account, rotations,
            history, listening data and tokens. Your playlists stay in Spotify as they are.</>
          <><strong>Disconnect PlayLS from Spotify</strong> on Spotify's{' '}
            <External href="https://www.spotify.com/account/apps/">Manage apps</External> page. PlayLS then
            can't reach your account. PlayLS checks its access daily, and an account disconnected this way is
            deleted automatically within 5 days. Log in again before then to keep it.</>
        </Items>
      </Section>

      <Section title="Changes and contact">
        <P>
          If this policy changes, the date at the top changes with it. For questions or deletion requests,
          open an issue on <External href={CONTACT_URL}>PlayLS's GitHub page</External>. Issues there are
          public, so don't include personal details. Ask for a private way to reach the developer instead.
        </P>
      </Section>
    </Container>
  </Box>
);

export default Privacy;
