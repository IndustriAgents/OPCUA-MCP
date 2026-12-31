import assert from 'node:assert/strict';
import test from 'node:test';
import { cell, parseMinutes, summarize } from './shift_report.mjs';

test('only good finite numeric readings contribute to statistics', () => {
  assert.deepEqual(summarize([
    { status: 'Good', value: 2 }, { status: 'Good', value: 4 },
    { status: 'Bad', value: 100 }, { status: 'Good', value: '12' },
    { status: 'Good', value: NaN }, { status: 'Good', value: Infinity },
  ]), [2, 4, 3, 2]);
  assert.deepEqual(summarize([]), ['—', '—', '—', 0]);
});

test('window and Markdown cells are validated', () => {
  assert.equal(parseMinutes([]), 10);
  assert.equal(parseMinutes(['--minutes', '5']), 5);
  for (const value of ['0', '1441', '-1', '1.5', 'x']) {
    assert.throws(() => parseMinutes(['--minutes', value]));
  }
  assert.throws(() => parseMinutes(['--write']));
  assert.equal(cell('a|b\nc'), 'a\\|b c');
});
