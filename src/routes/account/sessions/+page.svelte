<script lang="ts">
  import type { PageProps } from './$types';

  let { data }: PageProps = $props();
  const date = new Intl.DateTimeFormat('en', {
    dateStyle: 'medium',
    timeStyle: 'short',
    timeZone: 'UTC'
  });
</script>

<svelte:head>
  <title>Active sessions · {data.appName}</title>
</svelte:head>

{#snippet timestamp(seconds: number)}
  {@const value = new Date(seconds * 1000)}
  <time datetime={value.toISOString()}>{date.format(value)} UTC</time>
{/snippet}

<a href="/">Back to account</a>
<h1>Active sessions</h1>
<ul>
  {#each data.sessions as session, index (session.id)}
    <li>
      <h2 id={'session-' + index}>{session.device}</h2>
      {#if session.current}<p>This session</p>{/if}
      <dl>
        <div><dt>Created</dt><dd>{@render timestamp(session.created_at)}</dd></div>
        <div><dt>Last seen</dt><dd>{@render timestamp(session.last_seen_at)}</dd></div>
      </dl>
      <form method="post" action="/account/sessions/revoke" aria-labelledby={'session-' + index}>
        <input type="hidden" name="csrf_token" value={data.csrf_token} />
        <input type="hidden" name="session_id" value={session.id} />
        <button type="submit" id={'revoke-' + index}
          aria-labelledby={'revoke-' + index + ' session-' + index}>Sign out this session</button>
      </form>
    </li>
  {/each}
</ul>
<section aria-labelledby="sign-out-everywhere">
  <h2 id="sign-out-everywhere">Sign out everywhere</h2>
  <p>This signs you out of this browser, your other devices, and connected apps.</p>
  <form method="post" action="/account/sessions/revoke-all" aria-labelledby="sign-out-everywhere">
    <input type="hidden" name="csrf_token" value={data.csrf_token} />
    <button type="submit">Sign out everywhere</button>
  </form>
</section>

<style>
  a { color: var(--suite-color-accent); }
  ul { padding-inline-start: var(--suite-space-3); }
  li { border-block-end: 1px solid var(--suite-color-border); padding-block-end: var(--suite-space-3); }
  h2 { font-size: 1.125rem; }
  dl { display: flex; flex-wrap: wrap; gap: var(--suite-space-2); }
  dt { font-weight: 600; }
  dd { margin-inline-start: 0; }
  button {
    min-block-size: 3rem;
    padding-inline: var(--suite-space-2);
    border: 1px solid var(--suite-color-accent);
    border-radius: 0.375rem;
    background: var(--suite-color-surface);
    color: var(--suite-color-accent);
    font: inherit;
    cursor: pointer;
  }
</style>
