// Unit tests for the store helpers in web/todo/parse.js. Run: node web/tests/parse.test.mjs
import assert from 'node:assert/strict';
import { splitStores, joinStores, parseQuickAdd, splitLinks } from '../todo/parse.js';

assert.deepEqual(splitStores('Lidl, Hofer'), ['Lidl', 'Hofer']);
assert.deepEqual(splitStores(' lidl ,Lidl,, Hofer '), ['lidl', 'Hofer']);
assert.deepEqual(splitStores(null), []);
assert.deepEqual(splitStores(''), []);
assert.equal(joinStores(['Lidl', 'Hofer']), 'Lidl, Hofer');
assert.equal(joinStores(['Lidl', 'LIDL', ' ']), 'Lidl');
assert.equal(joinStores([]), null);

const known = ['Lidl', 'Hofer'];
assert.deepEqual(parseQuickAdd('carrots @lidl @hofer', known), { text: 'carrots', store: 'Lidl, Hofer', stores: ['Lidl', 'Hofer'], tags: [] });
assert.deepEqual(parseQuickAdd('milk 2l @hofer', known), { text: 'milk 2l', store: 'Hofer', stores: ['Hofer'], tags: [] });
assert.equal(parseQuickAdd('a @spar #x @lidl', known).store, 'Spar, Lidl');
assert.equal(parseQuickAdd('a @lidl @LIDL', known).store, 'Lidl');
assert.equal(parseQuickAdd('@lidl @hofer', known), null);
assert.equal(parseQuickAdd('mail me@x @lidl', known).text, 'mail me@x');
assert.equal(parseQuickAdd('plain', known).store, null);
assert.deepEqual(splitLinks('plain'), [{ text: 'plain' }]);
assert.deepEqual(splitLinks('see [A \\[x\\]](https://e.com/a_%28b%29) now'), [{ text: 'see ' }, { text: 'A [x]', href: 'https://e.com/a_%28b%29' }, { text: ' now' }]);
assert.deepEqual(splitLinks('go https://www.example.com/a/very/long/path/that/goes/on, ok'),
  [{ text: 'go ' }, { text: 'example.com/a/very/long/pat…', href: 'https://www.example.com/a/very/long/path/that/goes/on' }, { text: ', ok' }]);
assert.deepEqual(splitLinks('[x](javascript:alert(1))'), [{ text: '[x](javascript:alert(1))' }]);
console.log('parse tests ok');
