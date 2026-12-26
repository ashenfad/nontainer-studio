import assert from 'node:assert/strict'
import { test } from 'node:test'

import { canWrite, deleteWarnings, hasConnections, peerLabel } from './dependencies.js'

const row = (session, kind = 'service', name = 'stock') => ({
    session,
    title: session[0].toUpperCase() + session.slice(1),
    kind,
    name,
})
const deps = (items = [], complete = true) => ({
    uses: { items: [], complete: true },
    used_by: { items, complete },
})

test('a delete warning names who breaks and which service', () => {
    assert.deepEqual(deleteWarnings(deps([row('dashboard')])), [
        "Dashboard uses this session's stock service.",
    ])
    assert.deepEqual(
        deleteWarnings(deps([row('dashboard'), row('dashboard', 'service', 'prices')])),
        ["Dashboard uses this session's stock and prices services."],
    )
    assert.deepEqual(deleteWarnings(deps([row('dashboard'), row('reports')])), [
        "Dashboard and Reports use this session's stock service.",
    ])
    assert.deepEqual(deleteWarnings(deps(['a', 'b', 'c'].map((n) => row(n)))), [
        "A, B and C use this session's stock service.",
    ])
    assert.deepEqual(deleteWarnings(deps(['a', 'b', 'c', 'd'].map((n) => row(n)))), [
        "A, B and 2 others use this session's stock service.",
    ])
})

test('two sessions with one title are still two', () => {
    const twins = ['x', 'y'].map((n) => ({ ...row(n), title: 'New session' }))
    assert.deepEqual(deleteWarnings(deps(twins)), [
        "New session and New session use this session's stock service.",
    ])
})

test('a copied library outlives its source, so it warns about updates', () => {
    assert.deepEqual(deleteWarnings(deps([row('game', 'library', 'characters')])), [
        'Game keeps its copy of characters, without updates.',
    ])
    assert.deepEqual(
        deleteWarnings(deps([row('dashboard'), row('game', 'library', 'characters'), row('film', 'library', 'characters')])),
        [
            "Dashboard uses this session's stock service.",
            'Game and Film keep their copies of characters, without updates.',
        ],
    )
})

test('nothing found is only good news when everything was read', () => {
    assert.deepEqual(deleteWarnings(deps()), [])
    assert.deepEqual(deleteWarnings(deps([], false)), ["Some sessions couldn't be checked."])
})

test('there are connections to show when either side has one or is unknown', () => {
    assert.equal(hasConnections(null), false)
    assert.equal(hasConnections(deps()), false)
    assert.equal(hasConnections(deps([row('dashboard')])), true)
    assert.equal(hasConnections(deps([], false)), true)
})

test('anything but a GET can write', () => {
    assert.equal(canWrite('GET /api/stock'), false)
    assert.equal(canWrite('POST /api/reserve'), true)
    assert.equal(canWrite('DELETE /api/reserve'), true)
})

test('an untitled hidden session goes by its slug', () => {
    assert.equal(peerLabel({ session: '.memory', title: 'New session' }), '.memory')
    assert.equal(peerLabel({ session: '.memory', title: 'Memory' }), 'Memory')
    assert.equal(peerLabel({ session: 'a', title: 'New session' }), 'New session')
})
