import type React from 'react';
import { createPortal } from 'react-dom';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Check, Inbox, Loader2, Mail, TriangleAlert, X } from 'lucide-react';
import { notificationApi } from '../../api/notification';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import type {
  NotificationReceivers,
  SendReportReceiverErrorCode,
  SendReportResponse,
} from '../../types/notification';
import { cn } from '../../utils/cn';
import { readEmailSelection, writeEmailSelection } from '../../utils/emailSelection';
import { EmptyState, InlineAlert } from '../common';

type DialogPhase = 'loading' | 'ready' | 'sending' | 'done' | 'loadError';
type SelectionMode = 'single' | 'multiple';

interface EmailSendDialogProps {
  isOpen: boolean;
  onClose: () => void;
  /** 历史记录 ID；缺省时退化为按 stockCode 取最近一条记录 */
  recordId?: number;
  stockCode?: string;
  reportTitle: string;
}

function extractApiErrorMessage(error: unknown): string {
  const responseData = (error as { response?: { data?: unknown } })?.response?.data;
  if (responseData && typeof responseData === 'object') {
    const record = responseData as { message?: unknown; error?: unknown; detail?: unknown };
    if (typeof record.message === 'string' && record.message.trim()) return record.message.trim();
    if (typeof record.error === 'string' && record.error.trim()) return record.error.trim();
    if (typeof record.detail === 'string' && record.detail.trim()) return record.detail.trim();
  }
  if (error instanceof Error && error.message.trim()) return error.message.trim();
  return '';
}

export const EmailSendDialog: React.FC<EmailSendDialogProps> = ({
  isOpen,
  onClose,
  recordId,
  stockCode,
  reportTitle,
}) => {
  const { t } = useUiLanguage();
  const dialogRef = useRef<HTMLDivElement>(null);
  const [phase, setPhase] = useState<DialogPhase>('loading');
  const [reloadToken, setReloadToken] = useState(0);
  const [data, setData] = useState<NotificationReceivers | null>(null);
  const [mode, setMode] = useState<SelectionMode>('multiple');
  const [selected, setSelected] = useState<string[]>([]);
  const [remember, setRemember] = useState(true);
  const [result, setResult] = useState<SendReportResponse | null>(null);
  const [errorText, setErrorText] = useState('');

  const receivers = useMemo(() => data?.receivers ?? [], [data]);

  // Every open (or explicit retry) starts from a clean confirmation page:
  // the reset happens during render so the fetch effect stays side-effect free.
  const sessionKey = `${isOpen ? 'open' : 'closed'}#${reloadToken}`;
  const [prevSessionKey, setPrevSessionKey] = useState(sessionKey);
  if (prevSessionKey !== sessionKey) {
    setPrevSessionKey(sessionKey);
    setPhase('loading');
    setMode('multiple');
    setRemember(true);
    setResult(null);
    setErrorText('');
    setData(null);
    setSelected([]);
  }

  useEffect(() => {
    if (!isOpen) return undefined;
    let cancelled = false;

    notificationApi.getReceivers()
      .then((payload) => {
        if (cancelled) return;
        setData(payload);
        const allowed = payload.receivers;
        const serverSelection = payload.lastSelection.filter(address => allowed.includes(address));
        const localSelection = readEmailSelection().filter(address => allowed.includes(address));
        const preferred = serverSelection.length > 0 ? serverSelection : localSelection;
        setSelected(preferred.length > 0 ? preferred : allowed);
        setPhase('ready');
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setData(null);
        setSelected([]);
        setErrorText(extractApiErrorMessage(error));
        setPhase('loadError');
      });

    return () => {
      cancelled = true;
    };
  }, [isOpen, reloadToken]);

  // Close on Escape unless a send is in flight.
  useEffect(() => {
    if (!isOpen) return undefined;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && phase !== 'sending') {
        onClose();
      }
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, onClose, phase]);

  useEffect(() => {
    if (isOpen) {
      dialogRef.current?.focus();
    }
  }, [isOpen]);

  const switchMode = useCallback((nextMode: SelectionMode) => {
    setMode(nextMode);
    if (nextMode === 'single') {
      setSelected(current => (current.length > 1 ? [current[0]] : current));
    }
  }, []);

  const toggleReceiver = useCallback((address: string) => {
    if (mode === 'single') {
      setSelected([address]);
      return;
    }
    setSelected(current => (
      current.includes(address)
        ? current.filter(item => item !== address)
        : [...current, address]
    ));
  }, [mode]);

  const selectAll = useCallback(() => {
    setSelected(receivers);
    if (mode === 'single' && receivers.length > 1) {
      setSelected([receivers[0]]);
    }
  }, [mode, receivers]);

  const invertSelection = useCallback(() => {
    setSelected(current => receivers.filter(address => !current.includes(address)));
  }, [receivers]);

  const handleSend = useCallback(async () => {
    if (phase !== 'ready' || selected.length === 0) return;
    setPhase('sending');
    setErrorText('');
    try {
      const response = await notificationApi.sendReport({
        recordId,
        stockCode: recordId === undefined ? stockCode : undefined,
        receivers: selected,
        remember,
      });
      setResult(response);
      if (remember) {
        writeEmailSelection(response.remembered.length > 0 ? response.remembered : selected);
      }
      setPhase('done');
    } catch (error) {
      setErrorText(extractApiErrorMessage(error));
      setPhase('ready');
    }
  }, [phase, recordId, remember, selected, stockCode]);

  const describeErrorCode = useCallback((code?: SendReportReceiverErrorCode | null): string => {
    switch (code) {
      case 'authentication_failed':
        return t('email.error.authenticationFailed');
      case 'smtp_connect_failed':
        return t('email.error.smtpConnectFailed');
      case 'email_not_configured':
        return t('email.error.notConfigured');
      case 'send_failed':
        return t('email.error.sendFailed');
      default:
        return t('email.error.unknown');
    }
  }, [t]);

  if (!isOpen) return null;

  const isBusy = phase === 'sending';
  const canSend = phase === 'ready' && selected.length > 0;
  const canOfferSend = phase !== 'done'
    && phase !== 'loadError'
    && !(phase === 'ready' && receivers.length === 0);
  const summaryText = result
    ? result.failed === 0
      ? t('email.resultAllSuccess')
      : result.sent === 0
        ? t('email.resultAllFailed')
        : t('email.resultPartial')
    : '';

  const dialog = (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm transition-all"
      onClick={() => {
        if (!isBusy) onClose();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="email-send-dialog-title"
        tabIndex={-1}
        className="mx-4 flex max-h-[85vh] w-full max-w-lg flex-col rounded-xl border border-border/70 bg-elevated p-6 shadow-2xl animate-in fade-in zoom-in duration-200"
        onClick={event => event.stopPropagation()}
      >
        <div className="mb-1 flex items-start justify-between gap-3">
          <div className="flex min-w-0 items-center gap-2">
            <Mail className="h-5 w-5 shrink-0 text-cyan" aria-hidden="true" />
            <h3 id="email-send-dialog-title" className="truncate text-lg font-medium text-foreground">
              {t('email.dialogTitle')}
            </h3>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={isBusy}
            aria-label={t('common.close')}
            className="rounded-lg p-1 text-secondary-text transition-colors hover:bg-hover hover:text-foreground disabled:opacity-50"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
        <p className="mb-4 truncate text-xs text-muted-text" title={reportTitle}>{reportTitle}</p>

        <div className="min-h-[120px] flex-1 overflow-y-auto pr-1">
          {phase === 'loading' ? (
            <div className="flex items-center gap-2 py-8 text-sm text-secondary-text">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              <span>{t('common.loading')}</span>
            </div>
          ) : null}

          {phase === 'loadError' ? (
            <div className="space-y-3">
              <InlineAlert variant="danger" title={t('email.loadFailed')} message={errorText || t('email.error.unknown')} />
              <button
                type="button"
                onClick={() => setReloadToken(current => current + 1)}
                className="rounded-lg border border-border/70 px-4 py-2 text-sm font-medium text-secondary-text transition-colors hover:bg-hover hover:text-foreground"
              >
                {t('common.retry')}
              </button>
            </div>
          ) : null}

          {phase !== 'loading' && phase !== 'loadError' && receivers.length === 0 ? (
            <EmptyState
              icon={<Inbox className="h-8 w-8" aria-hidden="true" />}
              title={t('email.emptyTitle')}
              description={t('email.emptyDescription')}
            />
          ) : null}

          {phase !== 'loading' && phase !== 'loadError' && receivers.length > 0 ? (
            <div className="space-y-4">
              {data && !data.emailConfigured ? (
                <InlineAlert variant="warning" title={t('email.notConfigured')} message={t('email.notConfiguredHint')} />
              ) : null}
              {data?.sender ? (
                <p className="text-xs text-muted-text">
                  {t('email.senderLabel')}: <span className="font-mono">{data.sender}</span>
                </p>
              ) : null}

              <div className="flex flex-wrap items-center justify-between gap-2">
                <div role="group" aria-label={t('email.modeLabel')} className="inline-flex rounded-lg border border-border/70 p-0.5">
                  {(['single', 'multiple'] as SelectionMode[]).map(value => (
                    <button
                      key={value}
                      type="button"
                      aria-pressed={mode === value}
                      onClick={() => switchMode(value)}
                      disabled={isBusy || phase === 'done'}
                      className={cn(
                        'rounded-md px-3 py-1 text-xs font-medium transition-colors',
                        mode === value
                          ? 'bg-cyan/15 text-cyan'
                          : 'text-secondary-text hover:text-foreground',
                      )}
                    >
                      {value === 'single' ? t('email.modeSingle') : t('email.modeMultiple')}
                    </button>
                  ))}
                </div>
                {mode === 'multiple' ? (
                  <div className="flex items-center gap-2 text-xs">
                    <button
                      type="button"
                      onClick={selectAll}
                      disabled={isBusy || phase === 'done'}
                      className="rounded-md border border-border/70 px-2 py-1 text-secondary-text transition-colors hover:bg-hover hover:text-foreground disabled:opacity-50"
                    >
                      {t('email.selectAll')}
                    </button>
                    <button
                      type="button"
                      onClick={invertSelection}
                      disabled={isBusy || phase === 'done'}
                      className="rounded-md border border-border/70 px-2 py-1 text-secondary-text transition-colors hover:bg-hover hover:text-foreground disabled:opacity-50"
                    >
                      {t('email.invertSelection')}
                    </button>
                    <span className="text-muted-text">{t('email.selectedCount', { count: selected.length })}</span>
                  </div>
                ) : null}
              </div>

              <ul className="space-y-2">
                {receivers.map(address => {
                  const checked = mode === 'single' ? selected[0] === address : selected.includes(address);
                  return (
                    <li key={address}>
                      <label
                        className={cn(
                          'flex cursor-pointer items-center gap-3 rounded-lg border px-3 py-2 text-sm transition-colors',
                          checked
                            ? 'border-cyan/40 bg-cyan/5 text-foreground'
                            : 'border-border/60 text-secondary-text hover:bg-hover',
                        )}
                      >
                        <input
                          type={mode === 'single' ? 'radio' : 'checkbox'}
                          name="dsa-email-receiver"
                          value={address}
                          checked={checked}
                          onChange={() => toggleReceiver(address)}
                          disabled={isBusy || phase === 'done'}
                          className="h-4 w-4 cursor-pointer rounded border border-border/70 bg-base text-cyan focus:ring-2 focus:ring-cyan/20 focus:outline-none disabled:cursor-not-allowed disabled:opacity-50"
                        />
                        <span className="truncate font-mono">{address}</span>
                      </label>
                    </li>
                  );
                })}
              </ul>

              <label className="flex cursor-pointer items-start gap-3 rounded-lg border border-border/60 px-3 py-2">
                <input
                  type="checkbox"
                  checked={remember}
                  onChange={event => setRemember(event.target.checked)}
                  disabled={isBusy || phase === 'done'}
                  className="mt-0.5 h-4 w-4 cursor-pointer rounded border border-border/70 bg-base text-cyan focus:ring-2 focus:ring-cyan/20 focus:outline-none disabled:cursor-not-allowed disabled:opacity-50"
                />
                <span className="text-sm">
                  <span className="font-medium text-foreground">{t('email.remember')}</span>
                  <span className="mt-0.5 block text-xs text-muted-text">{t('email.rememberHint')}</span>
                </span>
              </label>

              {errorText ? (
                <InlineAlert
                  variant="danger"
                  message={t('email.requestFailed', { message: errorText })}
                />
              ) : null}

              {result ? (
                <div className="space-y-2 rounded-lg border border-border/60 px-3 py-2">
                  <p className="text-sm font-semibold text-foreground">{t('email.resultTitle')}</p>
                  <p className="text-sm text-secondary-text">{summaryText}</p>
                  <p className="text-xs text-muted-text">
                    {t('email.resultSummary', { sent: result.sent, failed: result.failed })}
                  </p>
                  <ul className="space-y-2">
                    {result.results.map(item => (
                      <li key={item.receiver} className="flex items-start gap-2 text-sm">
                        {item.success ? (
                          <Check className="mt-0.5 h-4 w-4 shrink-0 text-success" aria-hidden="true" />
                        ) : (
                          <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-danger" aria-hidden="true" />
                        )}
                        <div className="min-w-0">
                          <p className={cn('break-words [overflow-wrap:anywhere]', item.success ? 'text-foreground' : 'text-danger')}>
                            {t(item.success ? 'email.receiverOk' : 'email.receiverFailed', { email: item.receiver })}
                          </p>
                          {!item.success ? (
                            <p className="break-words text-xs text-muted-text [overflow-wrap:anywhere]">
                              {describeErrorCode(item.errorCode)}
                              {item.error ? `: ${item.error}` : ''}
                            </p>
                          ) : null}
                        </div>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>

        <div className="mt-5 flex justify-end gap-3">
          {canOfferSend ? (
            <>
              <button
                type="button"
                onClick={onClose}
                disabled={isBusy}
                className="rounded-lg border border-border/70 px-4 py-2 text-sm font-medium text-secondary-text transition-colors hover:bg-hover hover:text-foreground disabled:cursor-not-allowed disabled:opacity-60"
              >
                {t('common.cancel')}
              </button>
              <button
                type="button"
                onClick={() => void handleSend()}
                disabled={!canSend}
                className="inline-flex items-center gap-2 rounded-lg bg-cyan/80 px-4 py-2 text-sm font-medium text-foreground transition-colors hover:bg-cyan shadow-lg shadow-cyan/20 disabled:cursor-not-allowed disabled:opacity-60"
              >
                {isBusy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <Mail className="h-4 w-4" aria-hidden="true" />}
                {isBusy
                  ? t('email.sending')
                  : selected.length > 0
                    ? t('email.sendToCount', { count: selected.length })
                    : t('email.send')}
              </button>
            </>
          ) : (
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg bg-cyan/80 px-4 py-2 text-sm font-medium text-foreground transition-colors hover:bg-cyan shadow-lg shadow-cyan/20"
            >
              {t('email.done')}
            </button>
          )}
        </div>
      </div>
    </div>
  );

  return createPortal(dialog, document.body);
};
