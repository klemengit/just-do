// Unit tests for the suggestion matcher in web/todo/suggest.js. Run: node web/tests/suggest.test.mjs
import assert from 'node:assert/strict';
import { fold, suggest, wordAtCaret } from '../todo/suggest.js';

assert.equal(fold('Rateče'), 'ratece');

const c = (kind, name, also) => ({ kind, name, also });
const names = (q, cands, max) => suggest(q, cands, max).map((x) => `${x.kind}:${x.name}`);

// diacritics and case do not matter
assert.deepEqual(names('ratec', [c('context', 'Rateče')]), ['context:Rateče']);
assert.deepEqual(names('RATECE', [c('context', 'Rateče')]), ['context:Rateče']);
// name prefix, word prefix, no mid-word match
assert.deepEqual(names('ho', [c('context', 'Home')]), ['context:Home']);
assert.deepEqual(names('ho', [c('project', 'Build the house')]), ['project:Build the house']);
assert.deepEqual(names('ouse', [c('project', 'Build the house')]), []);
// rank: exact, name prefix, word prefix; then kind order
assert.deepEqual(names('home', [c('project', 'Sell the home'), c('tag', 'homework'), c('list', 'Home')]),
  ['list:Home', 'tag:homework', 'project:Sell the home']);
assert.deepEqual(names('ho', [c('state', 'Hold'), c('list', 'Hobby'), c('tag', 'hotel'), c('context', 'Home'), c('store', 'Hofer'), c('area', 'Hobbies'), c('project', 'Hogwarts')]),
  ['context:Home', 'store:Hofer', 'area:Hobbies', 'project:Hogwarts', 'tag:hotel']);
// at most 5, other names, no duplicates
assert.equal(suggest('a', Array.from({ length: 9 }, (_, k) => c('tag', `a${k}`))).length, 5);
assert.deepEqual(names('lat', [c('state', 'Someday', ['Later'])]), ['state:Someday']);
assert.deepEqual(names('ho', [c('tag', 'Home'), c('tag', 'home')]), ['tag:Home']);
assert.deepEqual(names('', [c('tag', 'a')]), []);

// the word at the caret
const w = (t, at = t.length, to = at) => wordAtCaret(t, at, to);
assert.deepEqual(w('call Ana hom'), { start: 9, end: 12, word: 'hom' });
assert.deepEqual(w('call hom Ana', 8), { start: 5, end: 8, word: 'hom' });
assert.equal(w('call hom na', 7), null);         // caret inside a word
assert.equal(w('call h'), null);                  // one letter
assert.equal(w('call 2l'), null);                 // one letter
assert.equal(w('call #ho'), null);                // tag
assert.equal(w('milk @ho'), null);                // store
assert.equal(w('see https://x.org'), null);       // link
assert.equal(w('call '), null);                   // after a space
assert.equal(w('call hom', 6, 8), null);          // a selection
assert.deepEqual(w('ho'), { start: 0, end: 2, word: 'ho' });
assert.deepEqual(w('Rateče'), { start: 0, end: 6, word: 'Rateče' });
console.log('suggest: ok');
