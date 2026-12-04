import { twinSecond } from './twin_controller.ts';
import type { createTwinController } from './twin_controller.ts';
import type { WhatIfDraft } from './what_if_types.ts';

export function bindTwinControls(host: HTMLElement, twin: ReturnType<typeof createTwinController>) {
  function saveDraft(form: HTMLFormElement) {
    twin.simulation.draft(Object.fromEntries(new FormData(form)) as WhatIfDraft);
  }
  host.addEventListener('click', (event) => {
    const button = (event.target as Element).closest<HTMLButtonElement>('button');
    if (!button || button.disabled) return;
    const { twinMode, twinSeek, twinPage, index, whatIfOffset, whatIfSpeed, twinSpeed } = button.dataset;
    if (twinMode === 'live' || twinMode === 'replay' || twinMode === 'what_if') void twin.select(twinMode);
    else if (twinSeek) { twin.pause(); void twin.seek(twinSeek); }
    else if (twinPage) twin.page(twinPage, Number(index));
    else if ('twinPlay' in button.dataset || 'whatIfPlay' in button.dataset) void twin.play();
    else if (whatIfSpeed || twinSpeed) twin.speed(Number(whatIfSpeed ?? twinSpeed));
    else if (whatIfOffset !== undefined) { twin.pause(); void twin.simulation.seek(Number(whatIfOffset)); }
    else if ('whatIfApproval' in button.dataset) void twin.simulation.approve();
  });
  host.addEventListener('input', (event) => {
    const field = event.target as HTMLInputElement;
    if (field.form?.id === 'what-if-form') saveDraft(field.form);
    if (field.id === 'twin-time') host.querySelector('output')!.textContent = twinSecond(field.valueAsNumber);
    if (field.id === 'what-if-offset') host.querySelector('#what-if-selected')!.textContent = field.value + ' s';
  });
  host.addEventListener('change', (event) => {
    const field = event.target as HTMLInputElement;
    if (field.form?.id === 'what-if-form') saveDraft(field.form);
    if (field.id === 'twin-time') { twin.pause(); void twin.seek(twinSecond(field.valueAsNumber)); }
    if (field.id === 'what-if-offset') { twin.pause(); void twin.simulation.seek(field.valueAsNumber); }
    if (field.id === 'what-if-run') void twin.simulation.select(field.value);
  });
  host.addEventListener('submit', (event) => {
    const form = event.target as HTMLFormElement;
    if (form.id !== 'what-if-form') return;
    event.preventDefault(); saveDraft(form); void twin.simulation.create();
  });
}
