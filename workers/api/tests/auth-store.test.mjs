import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { test } from 'node:test';

const migrations = new URL('../migrations/', import.meta.url);

test('signing out everywhere advances the credential epoch and ends only that member\'s sessions', () => {
  const db = new DatabaseSync(':memory:');
  for (const file of readdirSync(migrations).sort()) db.exec(readFileSync(new URL(file, migrations), 'utf8'));
  db.exec(`
    INSERT INTO accounts (sub, email, created_at) VALUES
      ('member', 'member@example.test', 0), ('other', 'other@example.test', 0);
    INSERT INTO auth_sessions VALUES
      ('caller', 'member', 0, 2000), ('laptop', 'member', 0, 2000), ('stranger', 'other', 0, 2000);
  `);
  const revokeAll = readFileSync(new URL('../src/auth/revoke_all_sessions.sql', import.meta.url), 'utf8')
    .split(';')
    .filter((sql) => sql.trim())
    .map((sql) => db.prepare(sql));
  for (const statement of revokeAll) statement.run('caller', 1000);
  const epoch = (sub) =>
    db.prepare('SELECT credential_epoch FROM account_profile_versions WHERE sub = ?').get(sub)?.credential_epoch;
  assert.equal(epoch('member'), 2);
  assert.equal(epoch('other'), undefined);
  assert.deepEqual(db.prepare('SELECT token_hash FROM auth_sessions').all().map(({ token_hash }) => token_hash), ['stranger']);
  db.close();
});
