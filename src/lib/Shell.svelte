<script lang="ts">
  import type { Snippet } from 'svelte';
  import './tokens.css';

  let {
    appName,
    home = '/',
    navigation,
    footer,
    children
  }: {
    appName: string;
    home?: string;
    navigation?: Snippet;
    footer?: Snippet;
    children: Snippet;
  } = $props();
</script>

<div class="shell" class:with-footer={footer}>
  {#if navigation}
    <a class="skip" href="#main-content">Skip to content</a>
  {/if}
  <header>
    <div class="container header-content">
      <a class="brand" href={home}>{appName}</a>
      {@render navigation?.()}
    </div>
  </header>

  <main class="container" id="main-content" tabindex="-1">
    {@render children()}
  </main>
  {#if footer}
    <footer>
      <div class="container">{@render footer()}</div>
    </footer>
  {/if}
</div>

<style>
  :global(body) {
    margin: 0;
  }

  .shell {
    min-block-size: 100dvh;
    background: var(--suite-color-background);
    color: var(--suite-color-text);
    font-family: var(--suite-font-body);
    line-height: 1.55;
  }

  .with-footer {
    display: flex;
    flex-direction: column;
  }

  header {
    border-block-end: 1px solid var(--suite-color-border);
    background: var(--suite-color-surface);
  }

  .container {
    max-inline-size: var(--suite-content-width);
    margin-inline: auto;
    padding-inline: var(--suite-space-3);
  }

  .header-content {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--suite-space-2);
    padding-block: var(--suite-space-2);
  }

  .brand {
    color: inherit;
    font-weight: 700;
    text-decoration: none;
  }

  main {
    padding-block: var(--suite-space-4);
  }

  .with-footer main {
    inline-size: calc(100% - 2 * var(--suite-space-3));
  }

  footer {
    margin-block-start: auto;
    padding-block: var(--suite-space-2);
    border-block-start: 1px solid var(--suite-color-border);
    background: var(--suite-color-surface);
  }

  .skip {
    position: absolute;
    inset-block-start: var(--suite-space-1);
    inset-inline-start: var(--suite-space-1);
    padding: var(--suite-space-1) var(--suite-space-2);
    background: var(--suite-color-surface);
    color: var(--suite-color-accent);
  }

  .skip:not(:focus) {
    clip-path: inset(50%);
  }
</style>
