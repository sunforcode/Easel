import { useCallback, useEffect, useRef, useState } from 'react';
import {
  fetchChannelsDownload, fetchDownloadJob, fetchSphLogin, startChannelsDownload,
  startDownload, startSphLogin,
} from '../lib/api';
import type { SphLoginState } from '../lib/api';

/**
 * 内容库的下载入口（多平台）。
 *
 * - 视频号分享链接（weixin.qq.com/sph/…）→ 后端元宝解析，不需要微信；
 * - 其他站点（B站/抖音/小红书/知乎/微博/X…）→ 走 yt-dlp 下载任务；
 * - 两者都在界面里显示同一套进度。
 */

interface Props {
  onDownloaded?: () => void;
}

type LoginJob = SphLoginState & { jobId: string };

type UiJob = {
  jobId: string;
  kind: 'sph' | 'ytdlp';
  state: string;
  percent: number;
  message?: string;
  name?: string;
};

const SPH_PATTERN = /^https?:\/\/weixin\.qq\.com\/sph\//i;
const NEEDS_LOGIN = /元宝|登录/;

export default function ChannelsDownload({ onDownloaded }: Props) {
  const [url, setUrl] = useState('');
  const [job, setJob] = useState<UiJob | null>(null);
  const [error, setError] = useState('');
  const [login, setLogin] = useState<LoginJob | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const doneRef = useRef(false);
  const lastUrlRef = useRef('');
  const startedAtRef = useRef(0);

  const busy = job?.state === 'scraping' || job?.state === 'creating' || job?.state === 'downloading';
  const loggingIn = login?.state === 'waiting';
  const needsLogin = NEEDS_LOGIN.test(error) || NEEDS_LOGIN.test(job?.message || '');

  const runDownload = useCallback(async (value: string) => {
    const target = value.trim();
    if (!target) return;
    setError('');
    doneRef.current = false;
    lastUrlRef.current = target;
    startedAtRef.current = Date.now();
    setElapsed(0);
    try {
      if (SPH_PATTERN.test(target)) {
        const { jobId } = await startChannelsDownload(target);
        setJob({ jobId: jobId as unknown as string, kind: 'sph', state: 'scraping', percent: 0, message: '正在解析链接…' });
      } else {
        const { jobId } = await startDownload(target);
        setJob({ jobId, kind: 'ytdlp', state: 'downloading', percent: 0, message: '正在下载…' });
      }
      setUrl('');
    } catch (err) {
      setError((err as Error).message || '开始下载失败');
    }
  }, []);

  // 计时：让「还在动」可见
  useEffect(() => {
    if (!busy) return;
    const timer = window.setInterval(() => {
      setElapsed(Math.max(0, Math.round((Date.now() - startedAtRef.current) / 1000)));
    }, 500);
    return () => window.clearInterval(timer);
  }, [busy]);

  // 进度轮询：两类任务分别取
  useEffect(() => {
    if (!job?.jobId || job.state === 'done' || job.state === 'error') return;
    let alive = true;

    const tick = async () => {
      try {
        if (job.kind === 'sph') {
          const next = await fetchChannelsDownload(job.jobId);
          if (!alive) return;
          setJob({ ...job, ...next, jobId: job.jobId, kind: 'sph' });
          if (next.state === 'done' && !doneRef.current) {
            doneRef.current = true;
            onDownloaded?.();
          }
          return;
        }
        const next = await fetchDownloadJob(job.jobId);
        if (!alive) return;
        const mapped: UiJob = {
          jobId: job.jobId,
          kind: 'ytdlp',
          state: next.state === 'success' ? 'done'
            : next.state === 'error' ? 'error'
            : 'downloading',
          percent: next.state === 'success' ? 100 : Math.max(0, Math.min(99, next.progress ?? 0)),
          message: next.state === 'error' ? (next.error || '下载失败')
            : next.state === 'success' ? '下载完成'
            : (next.message || '下载中…'),
          name: next.path ? next.path.split(/[\\/]/).pop() : next.title,
        };
        setJob(mapped);
        if (mapped.state === 'done' && !doneRef.current) {
          doneRef.current = true;
          onDownloaded?.();
        }
      } catch (err) {
        if (alive) {
          setJob({ ...job, state: 'error', message: (err as Error).message || '查询进度失败' });
        }
      }
    };

    void tick();
    const timer = window.setInterval(() => void tick(), 700);
    return () => { alive = false; window.clearInterval(timer); };
  }, [job?.jobId, job?.kind, job?.state, onDownloaded]);

  // 元宝扫码登录：成功后自动重试刚才那条链接
  useEffect(() => {
    if (!login || login.state !== 'waiting') return;
    let alive = true;
    const tick = async () => {
      try {
        const res = await fetchSphLogin(login.jobId);
        if (!alive) return;
        setLogin({ ...res, jobId: login.jobId });
        if (res.state === 'done' && lastUrlRef.current) {
          void runDownload(lastUrlRef.current);
        }
      } catch {
        /* 下一轮再试 */
      }
    };
    const timer = window.setInterval(() => void tick(), 2000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [login, runDownload]);

  const beginLogin = async () => {
    setError('');
    try {
      const { jobId } = await startSphLogin();
      setLogin({ jobId, state: 'waiting', message: '请在弹出的窗口里扫码' });
    } catch (err) {
      setError((err as Error).message || '打开登录窗口失败');
    }
  };

  const percent = Math.max(0, Math.min(100, job?.percent ?? 0));
  const failed = Boolean(error) || job?.state === 'error';
  const succeeded = job?.state === 'done';
  const baseMessage = error || job?.message || '';
  const message = busy
    ? `${baseMessage}（已等待 ${elapsed} 秒）`
    : succeeded
      ? `下载完成${job?.name ? `：${job.name}` : ''}`
      : baseMessage;

  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
      <input
        className="field"
        style={{ width: 300, height: 30 }}
        placeholder="粘贴视频号 / B站 / 抖音 / 小红书… 链接"
        value={url}
        disabled={busy}
        onChange={(e) => setUrl(e.target.value)}
        onKeyDown={(e) => { if (e.key === 'Enter') void runDownload(url); }}
      />
      <button className="btn btn-sm btn-primary" disabled={busy || !url.trim()} onClick={() => void runDownload(url)}>
        {busy ? '下载中…' : '下载'}
      </button>

      {(needsLogin || loggingIn) && (
        <button
          className="btn btn-sm"
          onClick={() => void beginLogin()}
          disabled={loggingIn}
          title="弹出腾讯元宝扫码登录窗口，扫完自动继续下载（仅视频号分享链接需要）"
          style={{ borderColor: 'var(--accent-start)', color: 'var(--accent-start)' }}
        >
          {loggingIn ? '等待扫码…' : '扫码登录元宝'}
        </button>
      )}

      {message && (
        <span
          style={{
            fontSize: 12, maxWidth: 380, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
            color: failed ? 'var(--red, #d9534f)' : succeeded ? 'var(--green)' : 'var(--text-secondary)',
          }}
          title={message}
        >
          {message}
        </span>
      )}

      {busy && (
        <span style={{ width: 90, height: 4, borderRadius: 999, background: 'var(--surface-hover)', overflow: 'hidden' }}>
          <span style={{
            display: 'block', width: `${percent}%`, height: '100%',
            background: 'var(--accent-start)', transition: 'width .3s',
          }} />
        </span>
      )}
    </div>
  );
}
