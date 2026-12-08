import { useCallback, useEffect, useState } from 'react';
import { fetchChannelsStatus, startChannels, stopChannels } from '../lib/api';
import type { ChannelsStatus } from '../lib/api';
import { IconRefresh, IconVideo } from './icons';

/**
 * 微信视频号。
 *
 * 这里不实现任何下载逻辑：页面用 iframe 内嵌旁挂服务（wx_channels_download）
 * 自带的管理界面（http://127.0.0.1:2022）。Easel 只负责启停与状态展示——
 * 它启动时会接管系统代理，所以停止时必须还原（后端 channels_service 负责）。
 */
export default function ChannelsPage() {
  const [status, setStatus] = useState<ChannelsStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [reloadAt, setReloadAt] = useState(0);

  const load = useCallback(() => {
    fetchChannelsStatus()
      .then((next) => { setStatus(next); setError(''); })
      .catch((err: Error) => setError(err.message || '读取服务状态失败'));
  }, []);

  useEffect(() => { load(); }, [load]);

  const start = async () => {
    setBusy(true);
    setError('');
    try {
      setStatus(await startChannels());
      setReloadAt(Date.now());
    } catch (err) {
      setError((err as Error).message || '启动失败');
    } finally {
      setBusy(false);
    }
  };

  const stop = async () => {
    setBusy(true);
    setError('');
    try {
      setStatus(await stopChannels());
    } catch (err) {
      setError((err as Error).message || '停止失败');
    } finally {
      setBusy(false);
    }
  };

  const running = Boolean(status?.running);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: 'calc(100vh - 96px)', gap: 12 }}>
      <div className="gallery-head" style={{ alignItems: 'center', flexShrink: 0 }}>
        <div>
          <h1 className="page-title" style={{ marginBottom: 2 }}>微信视频号</h1>
          <p className="page-subtitle" style={{ margin: 0 }}>
            {running
              ? '服务已就绪。界面由旁挂服务提供，Easel 内嵌显示。'
              : '首次使用需要启动服务：它会接管系统代理以拦截微信客户端的视频号流量。'}
          </p>
        </div>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexShrink: 0 }}>
          {status && (
            <span
              style={{
                fontSize: 12, padding: '3px 9px', borderRadius: 999,
                background: running ? 'color-mix(in srgb, var(--green) 14%, transparent)' : 'var(--surface-hover)',
                color: running ? 'var(--green)' : 'var(--text-secondary)',
              }}
            >
              {running ? '运行中' : '未运行'}
            </span>
          )}
          <button className="btn btn-sm" onClick={load}><IconRefresh size={14} /> 刷新</button>
          {running ? (
            <button className="btn btn-sm btn-danger" disabled={busy} onClick={() => void stop()}>
              {busy ? '停止中…' : '停止服务'}
            </button>
          ) : (
            <button className="btn btn-sm btn-primary" disabled={busy || !status?.installed} onClick={() => void start()}>
              {busy ? '启动中…' : '启动服务'}
            </button>
          )}
        </div>
      </div>

      {error && <div className="notice-error" style={{ flexShrink: 0 }}>{error}</div>}

      {!status?.installed && status && (
        <div className="notice-error" style={{ flexShrink: 0 }}>
          安装包内没有视频号服务（vendor/wx_channels 缺失）。请用 desktop/build-runtime.sh 重新组装。
        </div>
      )}

      {running ? (
        <iframe
          key={reloadAt}
          src={status?.embedUrl}
          title="微信视频号"
          style={{
            flex: 1, width: '100%', border: '1px solid var(--border)',
            borderRadius: 'var(--radius)', background: 'var(--surface)',
          }}
        />
      ) : (
        <div className="empty-state" style={{ flex: 1 }}>
          <div className="empty-icon"><IconVideo size={44} /></div>
          <p style={{ maxWidth: 520, lineHeight: 1.8 }}>
            点「启动服务」后，这里会显示视频号下载界面。
            <br />
            启动时它会把系统代理指向 <code>127.0.0.1:{status?.proxyPort ?? 2023}</code>，
            这样才能拦截微信客户端的视频请求；停止时 Easel 会还原代理。
          </p>
          <p style={{ fontSize: 12.5, color: 'var(--text-tertiary)', maxWidth: 520 }}>
            下载目录：{status?.downloadDir || '—'}
          </p>
        </div>
      )}
    </div>
  );
}
