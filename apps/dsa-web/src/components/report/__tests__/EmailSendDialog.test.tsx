import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { notificationApi } from '../../../api/notification';
import { UiLanguageProvider } from '../../../contexts/UiLanguageContext';
import { EMAIL_SELECTION_STORAGE_KEY } from '../../../utils/emailSelection';
import { UI_LANGUAGE_STORAGE_KEY } from '../../../utils/uiLanguage';
import { EmailSendDialog } from '../EmailSendDialog';

vi.mock('../../../api/notification', () => ({
  notificationApi: {
    getReceivers: vi.fn(),
    sendReport: vi.fn(),
  },
}));

const receiversPayload = {
  receivers: ['2966579796@qq.com', 'user2@example.com'],
  lastSelection: [] as string[],
  sender: 'sender@qq.com',
  emailConfigured: true,
  rememberedAt: null,
};

function renderDialog(overrides: Partial<React.ComponentProps<typeof EmailSendDialog>> = {}) {
  const onClose = vi.fn();
  const result = render(
    <UiLanguageProvider>
      <EmailSendDialog
        isOpen
        onClose={onClose}
        recordId={42}
        reportTitle="贵州茅台-600519"
        {...overrides}
      />
    </UiLanguageProvider>,
  );
  return { onClose, ...result };
}

describe('EmailSendDialog', () => {
  beforeEach(() => {
    vi.mocked(notificationApi.getReceivers).mockReset();
    vi.mocked(notificationApi.sendReport).mockReset();
    window.localStorage.clear();
    // 固定中文界面语言，避免测试机 navigator.language 影响断言
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');
  });

  it('preselects every configured receiver and sends the chosen ones', async () => {
    vi.mocked(notificationApi.getReceivers).mockResolvedValue({ ...receiversPayload });
    vi.mocked(notificationApi.sendReport).mockResolvedValue({
      success: true,
      sent: 2,
      failed: 0,
      results: [
        { receiver: '2966579796@qq.com', success: true, errorCode: null, error: null },
        { receiver: 'user2@example.com', success: true, errorCode: null, error: null },
      ],
      remembered: ['2966579796@qq.com', 'user2@example.com'],
      recordId: 42,
      stockCode: '600519',
      reportTitle: '贵州茅台(600519)',
    });

    const { onClose } = renderDialog();

    expect(await screen.findByText('2966579796@qq.com')).toBeInTheDocument();
    expect(screen.getByText('已选 2 个')).toBeInTheDocument();
    expect(screen.getByLabelText(/记住我的选择/)).toBeChecked();

    fireEvent.click(screen.getByRole('button', { name: '发送到 2 个邮箱' }));

    await waitFor(() => expect(notificationApi.sendReport).toHaveBeenCalledTimes(1));
    expect(notificationApi.sendReport).toHaveBeenCalledWith({
      recordId: 42,
      stockCode: undefined,
      receivers: ['2966579796@qq.com', 'user2@example.com'],
      remember: true,
    });

    expect(await screen.findByText('全部发送成功')).toBeInTheDocument();
    const closeButtons = screen.getAllByRole('button', { name: '关闭' });
    fireEvent.click(closeButtons[closeButtons.length - 1]);
    expect(onClose).toHaveBeenCalled();
  });

  it('supports single-select mode', async () => {
    vi.mocked(notificationApi.getReceivers).mockResolvedValue({ ...receiversPayload });

    renderDialog();

    expect(await screen.findByText('2966579796@qq.com', { selector: 'span' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '单选' }));

    expect(screen.getByRole('radio', { name: '2966579796@qq.com' })).toBeChecked();
    expect(screen.getByRole('radio', { name: 'user2@example.com' })).not.toBeChecked();

    fireEvent.click(screen.getByRole('radio', { name: 'user2@example.com' }));
    expect(screen.getByRole('radio', { name: 'user2@example.com' })).toBeChecked();
    expect(screen.getByRole('button', { name: '发送到 1 个邮箱' })).toBeEnabled();
  });

  it('supports select all and invert selection in multi-select mode', async () => {
    vi.mocked(notificationApi.getReceivers).mockResolvedValue({ ...receiversPayload });

    renderDialog();

    expect(await screen.findByText('已选 2 个')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '反选' }));
    expect(screen.getByText('已选 0 个')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '发送' })).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: '全选' }));
    expect(screen.getByText('已选 2 个')).toBeInTheDocument();
  });

  it('shows which address failed and why', async () => {
    vi.mocked(notificationApi.getReceivers).mockResolvedValue({ ...receiversPayload });
    vi.mocked(notificationApi.sendReport).mockResolvedValue({
      success: false,
      sent: 1,
      failed: 1,
      results: [
        { receiver: '2966579796@qq.com', success: true, errorCode: null, error: null },
        {
          receiver: 'user2@example.com',
          success: false,
          errorCode: 'authentication_failed',
          error: null,
        },
      ],
      remembered: ['2966579796@qq.com', 'user2@example.com'],
      recordId: 42,
      stockCode: '600519',
      reportTitle: '贵州茅台(600519)',
    });

    renderDialog();

    expect(await screen.findByText('已选 2 个')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '发送到 2 个邮箱' }));

    expect(await screen.findByText('部分地址发送失败')).toBeInTheDocument();
    expect(screen.getByText('user2@example.com 发送失败')).toBeInTheDocument();
    expect(screen.getByText('邮箱授权码无效，或该邮箱未开启 SMTP 服务')).toBeInTheDocument();
  });

  it('prefers the remembered selection from the API', async () => {
    vi.mocked(notificationApi.getReceivers).mockResolvedValue({
      ...receiversPayload,
      lastSelection: ['user2@example.com'],
    });

    renderDialog();

    expect(await screen.findByText('已选 1 个')).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'user2@example.com' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '2966579796@qq.com' })).not.toBeChecked();
  });

  it('falls back to the localStorage selection when the API remembers nothing', async () => {
    window.localStorage.setItem(EMAIL_SELECTION_STORAGE_KEY, JSON.stringify(['2966579796@qq.com']));
    vi.mocked(notificationApi.getReceivers).mockResolvedValue({ ...receiversPayload });

    renderDialog();

    expect(await screen.findByText('已选 1 个')).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: '2966579796@qq.com' })).toBeChecked();
  });

  it('shows an empty state when no receiver is configured', async () => {
    vi.mocked(notificationApi.getReceivers).mockResolvedValue({
      receivers: [],
      lastSelection: [],
      sender: null,
      emailConfigured: false,
      rememberedAt: null,
    });

    renderDialog();

    expect(await screen.findByText('还没有配置收件人')).toBeInTheDocument();
    expect(screen.getByText(/EMAIL_RECEIVERS/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /发送到/ })).toBeNull();
  });
});
