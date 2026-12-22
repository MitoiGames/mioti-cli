import { localSlot, onSize } from './mioti.js';

const field = document.querySelector('main');
const panel = document.querySelector('section');
const start = document.querySelector('#start');
const target = document.querySelector('#beacon');
const score = document.querySelector('#score');
const record = document.querySelector('#best');
const slot = localSlot('beacon-bay', 'record-v1');
let best = slot.read();
let hits = 0;
let began = 0;
const seconds = ms => (ms / 1000).toFixed(2) + 's';

function showBest() {
  record.textContent = Number.isFinite(best) ? 'Best ' + seconds(best) : 'First run';
}

function move() {
  target.style.left = 10 + Math.random() * Math.max(0, field.clientWidth - 68) + 'px';
  target.style.top = 10 + Math.random() * Math.max(0, field.clientHeight - 68) + 'px';
}

onSize(field, move);
showBest();
start.addEventListener('click', () => {
  hits = 0;
  score.textContent = '0 / 8';
  panel.hidden = true;
  target.hidden = false;
  began = performance.now();
  move();
});
target.addEventListener('click', () => {
  score.textContent = ++hits + ' / 8';
  if (hits < 8) return move();
  const elapsed = performance.now() - began;
  if (!Number.isFinite(best) || elapsed < best) best = elapsed;
  const stored = slot.write(best);
  showBest();
  target.hidden = true;
  panel.hidden = false;
  panel.querySelector('h1').textContent = 'Bay lit in ' + seconds(elapsed);
  panel.querySelector('p').textContent = stored ? 'Can you beat your best time?' : 'Record kept for this session.';
  start.textContent = 'Play again';
  start.focus();
});
