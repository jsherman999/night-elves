/** Run from the root of a Panzer War checkout with Node 26. No package install. */
import { registerHooks } from 'node:module';
import { pathToFileURL } from 'node:url';
import { isDeepStrictEqual } from 'node:util';

const root = pathToFileURL(process.cwd() + '/');
const hex = new URL('packages/hex/src/index.ts', root).href;
// The game uses a workspace alias and extensionless TypeScript imports.
registerHooks({
  resolve(id, context, next) {
    if (id === '@panzerwar/hex') return next(hex, context);
    return next(/^\.\.?\/[^.]+$/.test(id) ? id + '.ts' : id, context);
  },
});
const { hexKey } = await import(hex);
const { SCENARIOS, newGame, apply, botPlayPhase, onMap, currentScore } =
  await import(new URL('packages/pl/src/index.ts', root));

function check(ok, message) {
  if (!ok) throw new Error(message);
}

function validate(state) {
  const units = new Map(state.units.map(u => [u.id, u]));
  check(units.size === state.units.length, 'Duplicate unit ID');
  const stacks = new Map();
  for (const [key, n] of Object.entries(state.wrecks)) {
    check(Number.isInteger(n) && n >= 0 && n <= 3, 'Invalid wreck count at ' + key);
  }
  for (const u of state.units) {
    const key = hexKey(u.hex);
    check(onMap(state.map, u.hex), 'Off map: ' + u.id + ' at ' + key);
    check(Number.isFinite(u.mp) && u.mp >= 0, 'Invalid movement points for ' + u.id);
    if (u.loadedOn) {
      const carrier = units.get(u.loadedOn);
      check(carrier && !carrier.loadedOn && carrier.side === u.side && hexKey(carrier.hex) === key,
            'Invalid transport for ' + u.id);
      continue;
    }
    const stack = stacks.get(key) ?? { side: u.side, size: state.wrecks[key] ?? 0 };
    check(stack.side === u.side, 'Opposing units at ' + key);
    stack.size++;
    check(stack.size <= 4, 'Stacking limit exceeded at ' + key + ' (maximum 4)');
    stacks.set(key, stack);
  }
  for (const n of Object.values(currentScore(state))) {
    check(Number.isFinite(n) && n >= 0, 'Invalid score');
  }
}

function play(id, seed) {
  let state, action, moves = 0;
  try {
    state = newGame(id, seed);
    validate(state);
    const limit = state.maxTurns * 6; // three phases per side per turn
    for (let i = 0; !state.winner; i++) {
      check(i < limit, 'Phase limit exceeded');
      const before = [state.turn, state.active, state.phase].join('/');
      action = null;
      const phase = botPlayPhase(state);
      // Replay every accepted bot action to catch transient corruption and desyncs.
      for (action of phase.actions) {
        moves++;
        const next = apply(state, action);
        check(next.ok, 'Illegal bot action: ' + next.error);
        state = next.state;
        validate(state);
      }
      check(state.winner || before !== [state.turn, state.active, state.phase].join('/'),
            'Bot failed to advance the phase');
      check(isDeepStrictEqual(state, phase.state), 'Bot and replay states disagree');
    }
    check(['allied', 'german', 'draw'].includes(state.winner) && moves > 0, 'Invalid outcome');
    return { winner: state.winner, moves };
  } catch (e) {
    return { error: e.message, scenario: state?.name, turn: state?.turn, side: state?.active,
             phase: state?.phase, moves, action };
  }
}

const [id, seed] = process.argv.slice(2);
if (!id) console.log(JSON.stringify(SCENARIOS.map(s => s.id)));
else console.log(JSON.stringify(play(id, Number(seed))));
