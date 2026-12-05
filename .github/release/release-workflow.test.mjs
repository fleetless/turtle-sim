// SPDX-License-Identifier: Apache-2.0
// What release.yml must keep around its image scan (fleetless/fleetless#1419):
// each leg scans the digest it pushed, after the push and nothing letting a
// red scan through, and `publish`, which names the image, waits for both
// legs. The workflow is read as text; nothing here runs it.
//
//   node --test '.github/release/*.test.mjs'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'

const text = readFileSync(new URL('../workflows/release.yml', import.meta.url), 'utf8')

/** A job's text: from its `  name:` line to the next job's. */
const job = (name) => {
  const m = text.match(new RegExp(`^  ${name}:\\n([\\s\\S]*?)(?=^  [a-z][a-z-]*:\\n|(?![\\s\\S]))`, 'm'))
  assert.ok(m, `job ${name}`)
  return m[1]
}

/** A step's text, by its name: from its `- name:` to the next step. */
const step = (jobText, name) => {
  const m = jobText.match(new RegExp(`^      - name: ${name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\n([\\s\\S]*?)(?=^      - |(?![\\s\\S]))`, 'm'))
  assert.ok(m, `step ${name}`)
  return m[1]
}

test('each leg scans the digest it pushed, after the push, with nothing letting a red scan through', () => {
  const image = job('image')
  const push = image.indexOf('push-by-digest=true')
  const handOn = image.indexOf('- name: hand the digest on')
  const scan = image.indexOf('- name: image scan, High and Critical with a fix')
  assert.ok(push > -1 && push < handOn && handOn < scan, 'push, hand the digest on, scan')
  const body = step(image, 'image scan, High and Critical with a fix')
  assert.doesNotMatch(body, /^\s+if:/m)
  assert.doesNotMatch(body, /continue-on-error/)
  assert.match(body, /DIGEST: \$\{\{ steps\.push\.outputs\.digest \}\}/)
  assert.match(body, /node \.github\/release\/scanning\.mjs image --ref "\$IMAGE@\$DIGEST" --public/)
  assert.doesNotMatch(image, /continue-on-error/)
})

test('publish, which names the image, waits for both legs', () => {
  const publish = job('publish')
  assert.match(publish, /^    needs: \[prepare, image\]$/m)
  assert.match(publish, /needs\.image\.result == 'success'/)
})
