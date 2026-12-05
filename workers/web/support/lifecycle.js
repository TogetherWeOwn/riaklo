export async function maintainSupport(env) {
  const db = env.SUPPORT_DB;
  if (!db) return;
  await db.batch([
    db.prepare("DELETE FROM support_cases WHERE purge_at <= datetime('now')"),
    db.prepare("DELETE FROM support_access_log WHERE occurred_at <= datetime('now', '-3 years', 'floor')")
  ]);
  if (!env.SUPPORT_EMAIL_ROUTE || !env.SUPPORT_EMAIL_FROM || !env.SUPPORT_EMAIL) return;

  // The notice goes to the existing staff inbox. Staff read reports through
  // the authenticated and audited endpoint.
  const pending = await db.prepare(`SELECT id FROM support_cases
    WHERE notified_at IS NULL AND closed_at IS NULL ORDER BY id LIMIT 100`).all();
  if (pending.results.length === 0) return;
  await env.SUPPORT_EMAIL_ROUTE.send({
    from: env.SUPPORT_EMAIL_FROM,
    to: env.SUPPORT_EMAIL,
    subject: 'New support reports',
    text: 'New reports are available in the staff support queue.'
  });
  await db.batch(pending.results.map(({ id }) =>
    db.prepare("UPDATE support_cases SET notified_at = datetime('now') WHERE id = ?").bind(id)
  ));
}
