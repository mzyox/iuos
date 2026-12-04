import { fetchApprovals, submitDecision } from './api.ts';
import { paint } from './render_chat.ts';
import { approvalStatus, isExpired, renderApproval, renderApprovalQueue, renderSagaProgress } from './render_cockpit.ts';
import type { ApprovalEvent, ApprovalTicket, SagaProgressEvent } from './types.ts';

interface WorkstationApprovalOptions {
  kernelUrl: string; token: string; dialog: HTMLDialogElement;
  allowed: (ticket?: ApprovalTicket) => boolean;
  confirm: (ticket: ApprovalTicket) => Promise<boolean>;
  auto: () => boolean; changed: () => void; committed: () => void;
}
class WorkstationApprovals {
  private options: WorkstationApprovalOptions;
  private pending = new Map<string, ApprovalTicket>();
  private ticket?: ApprovalTicket;
  private queued?: ApprovalTicket;
  private revision = 0;
  private listRevision = 0;
  private available = false;
  private deciding = false;
  private timer?: number;

  constructor(options: WorkstationApprovalOptions) { this.options = options; }
  tickets() { return this.available ? [...this.pending.values()] : []; }
  dispose() { clearTimeout(this.timer); }
  private update() {
    this.dispose();
    let soonest = Infinity;
    for (const [id, item] of this.pending) {
      if (isExpired(item)) this.pending.delete(id);
      else soonest = Math.min(soonest, item.expires_at_unix * 1000);
    }
    if (this.queued && isExpired(this.queued)) this.queued = undefined;
    if (this.ticket?.status === 'pending' && isExpired(this.ticket)) this.resolve({ ...this.ticket, status: 'expired' });
    else if (this.ticket?.status === 'pending') soonest = Math.min(soonest, this.ticket.expires_at_unix * 1000);
    if (Number.isFinite(soonest)) {
      this.timer = window.setTimeout(() => { this.update(); void this.refresh(); }, Math.max(250, soonest - Date.now() + 50));
    }
    document.getElementById('pending-count')!.textContent = this.available ? String(this.pending.size) : '—';
    document.getElementById('pending')!.classList.toggle('warn', this.pending.size > 0);
    if (this.options.dialog.open && !this.ticket) paint('approval-body', renderApprovalQueue(this.tickets(), this.available));
    this.options.changed();
  }
  showApprovals(next?: ApprovalTicket) {
    if (!this.options.allowed(next)) return;
    this.ticket = next;
    paint('approval-body', next ? renderApproval(next, Boolean(this.options.token)) : renderApprovalQueue(this.tickets(), this.available));
    if (!this.options.dialog.open) this.options.dialog.showModal();
    if (next && this.queued?.approval_id === next.approval_id) this.queued = undefined;
    this.update();
  }
  openId(id: string) { if (this.pending.has(id)) this.showApprovals(this.pending.get(id)); }
  autoOpen() {
    if (!this.queued || !this.options.auto() || document.querySelector('dialog[open]')) return;
    this.showApprovals(this.queued);
  }
  private resolve(next: ApprovalTicket) {
    this.pending.delete(next.approval_id);
    if (this.queued?.approval_id === next.approval_id) this.queued = undefined;
    if (!this.options.dialog.open || this.ticket?.approval_id !== next.approval_id) return;
    this.ticket = next;
    const form = document.getElementById('decision-form');
    if (!form || next.status === 'expired') return paint('approval-body', renderApproval(next, Boolean(this.options.token)));
    const verdict = document.getElementById('approval-verdict')!;
    verdict.textContent = approvalStatus(next);
    verdict.className = next.status === 'committed' ? 'pill good' : next.status === 'recovery_required' ? 'pill bad' : 'pill';
    this.feedback([approvalStatus(next), next.decision_note].filter(Boolean).join(' · '));
    for (const button of form.querySelectorAll('button')) button.setAttribute('aria-disabled', 'true');
  }
  private feedback(message: string) {
    const status = document.getElementById('decision-status');
    if (status) { status.textContent = message; status.hidden = !message; }
  }
  async refresh() {
    const started = this.revision, req = ++this.listRevision;
    const list = await fetchApprovals(this.options.kernelUrl).catch(() => null);
    if (started !== this.revision || req !== this.listRevision) return;
    this.available = list !== null;
    if (list) {
      this.pending.clear();
      for (const item of list) {
        if (item.status === 'pending' && !isExpired(item)) this.pending.set(item.approval_id, item);
        else if (this.ticket?.approval_id === item.approval_id && this.ticket.status !== item.status) this.resolve(item);
      }
    }
    this.update();
  }
  event(event: ApprovalEvent) {
    this.revision++; this.available = true;
    if (event.type === 'approval.resolved') this.resolve(event.ticket);
    else if (!isExpired(event.ticket)) {
      this.pending.set(event.ticket.approval_id, event.ticket);
      if (!this.options.dialog.open) this.queued = event.ticket;
      this.autoOpen();
    }
    this.update();
  }
  progress(event: SagaProgressEvent) {
    if (this.options.dialog.open && (this.ticket?.approval_id === event.approval_id || this.ticket?.tx_id === event.tx_id)) {
      paint('saga-progress', renderSagaProgress(event));
    }
  }
  async decide(form: HTMLFormElement, submitter: HTMLElement) {
    const ticket = this.ticket;
    if (!this.options.token || this.deciding || ticket?.status !== 'pending' || isExpired(ticket)) return;
    if (!this.options.allowed(ticket)) return this.feedback('预演或审批状态已变更，请返回沙盘重新核实。');
    const fields = new FormData(form, submitter), actor = String(fields.get('actor') ?? '').trim();
    const decision = fields.get('decision');
    if (decision !== 'approve' && decision !== 'reject') return;
    if (!actor) return this.feedback('请输入操作员姓名。');
    this.deciding = true;
    this.feedback('正在核实审批状态…');
    try {
      if (!(await this.options.confirm(ticket)) || !this.options.dialog.open || this.ticket !== ticket ||
          !this.options.allowed(ticket) || isExpired(ticket)) return this.feedback('当前状态不允许签批，请重新核实。');
      const resolved = await submitDecision(this.options.kernelUrl, ticket.approval_id, this.options.token, {
        approved: decision === 'approve', actor, decision_note: String(fields.get('decision_note') ?? ''),
      });
      this.revision++; this.resolve(resolved); this.update(); this.options.committed();
    } catch (error) {
      await this.refresh();
      if (form.isConnected && (this.ticket?.status === 'pending' || this.ticket?.status === 'dispatching')) {
        this.feedback(error instanceof Error ? error.message : '审批提交失败。');
      }
    } finally { this.deciding = false; }
  }
}

export function createWorkstationApprovals(options: WorkstationApprovalOptions) {
  return new WorkstationApprovals(options);
}
