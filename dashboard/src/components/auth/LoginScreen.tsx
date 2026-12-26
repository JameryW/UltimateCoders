import { useId, useState, type FormEvent } from "react";
import "../../styles/login.css";

interface LoginScreenProps {
  onLogin: (username: string, password: string) => Promise<boolean>;
  loginError?: string | null;
}

function UserIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <circle cx="12" cy="8" r="3.6" />
      <path d="M4.5 20.5c.5-4.1 3.6-6.7 7.5-6.7s7 2.6 7.5 6.7" />
    </svg>
  );
}

function LockIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <rect x="5" y="10.5" width="14" height="10" rx="1.6" />
      <path d="M8 10.5V8a4 4 0 0 1 8 0v2.5M12 14.5v2.5" />
    </svg>
  );
}

/**
 * Operator sign-in for the command center. Both factors are required and
 * checked by the Dashboard API; the browser never validates credentials on
 * its own. The screen deliberately owns the full viewport (like the terminal
 * routes) so it does not depend on dashboard layout CSS having loaded.
 */
export function LoginScreen({ onLogin, loginError }: LoginScreenProps) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [dismissedError, setDismissedError] = useState(false);
  const fieldId = useId();
  const usernameId = `${fieldId}-username`;
  const passwordId = `${fieldId}-password`;
  const errorId = `${fieldId}-error`;
  const visibleError = dismissedError ? null : loginError;

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitting) return;
    const name = username.trim();
    if (!name || !password) return;
    setDismissedError(false);
    setSubmitting(true);
    try {
      await onLogin(name, password);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="uc-login">
      <div className="uc-login-atmosphere" aria-hidden="true">
        <span className="uc-login-glow uc-login-glow-a" />
        <span className="uc-login-glow uc-login-glow-b" />
        <span className="uc-login-gridlines" />
      </div>
      <main className="uc-login-stage">
        <section className="uc-login-shell" aria-labelledby={`${fieldId}-title`}>
          <aside className="uc-login-brand">
            <div className="uc-login-brandline">
              <span className="uc-login-mark" aria-hidden="true">UC</span>
              <div>
                <strong>ULTIMATE<span>AGENTS</span></strong>
                <small>GENERAL AGENT RUNTIME</small>
              </div>
            </div>
            <div className="uc-login-brandcopy">
              <div className="uc-login-kicker"><i aria-hidden="true" />OPERATIONS · COMMAND CENTER</div>
              <h1>观察每一次执行，<br /><em>决定下一步动作。</em></h1>
              <p>分布式 Agent 运行时的控制面。登录后管理任务与 Worker，进入实时决策工作室，在同一套运行时上完成观察、判断与提交。</p>
            </div>
            <ul className="uc-login-features" aria-label="控制台能力">
              <li>
                <span className="uc-login-feature-no">01</span>
                <div><strong>任务编排与事件流</strong><small>DAG · Worker · WatchTask</small></div>
                <em>gRPC-Web</em>
              </li>
              <li>
                <span className="uc-login-feature-no">02</span>
                <div><strong>实时媒体与决策工作室</strong><small>WebRTC · Valen-CUA-Preview</small></div>
                <em>LIVE</em>
              </li>
              <li>
                <span className="uc-login-feature-no">03</span>
                <div><strong>安全策略与可观察性</strong><small>confidence gates · audit trail</small></div>
                <em>GATED</em>
              </li>
            </ul>
            <div className="uc-login-brandfoot">
              <span>OBSERVE</span><i aria-hidden="true">→</i><span>DECIDE</span><i aria-hidden="true">→</i><span>COMMIT</span>
              <b>LOCAL-FIRST</b>
            </div>
          </aside>

          <section className="uc-login-panel">
            <div className="uc-login-panel-head">
              <span className="uc-login-access"><i aria-hidden="true" />SECURE ACCESS</span>
              <small>OPERATOR / 01</small>
            </div>
            <h2 id={`${fieldId}-title`}>登录控制台</h2>
            <p className="uc-login-sub">使用 Dashboard 用户名和密码继续。</p>

            <form className="uc-login-form" onSubmit={(event) => void handleSubmit(event)}>
              <label className="uc-login-label" htmlFor={usernameId}>
                <span>用户名</span><small>USERNAME</small>
              </label>
              <div className="uc-login-field">
                <span className="uc-login-icon"><UserIcon /></span>
                <input
                  id={usernameId}
                  name="username"
                  type="text"
                  value={username}
                  onChange={(event) => {
                    setUsername(event.target.value);
                    setDismissedError(true);
                  }}
                  placeholder="输入用户名"
                  autoComplete="username"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  maxLength={256}
                  required
                  autoFocus
                  disabled={submitting}
                  aria-invalid={Boolean(visibleError)}
                  aria-describedby={visibleError ? errorId : undefined}
                />
              </div>

              <label className="uc-login-label" htmlFor={passwordId}>
                <span>密码</span><small>PASSWORD</small>
              </label>
              <div className="uc-login-field has-action">
                <span className="uc-login-icon"><LockIcon /></span>
                <input
                  id={passwordId}
                  name="password"
                  type={showPassword ? "text" : "password"}
                  value={password}
                  onChange={(event) => {
                    setPassword(event.target.value);
                    setDismissedError(true);
                  }}
                  placeholder="输入密码"
                  autoComplete="current-password"
                  spellCheck={false}
                  maxLength={4096}
                  required
                  disabled={submitting}
                  aria-invalid={Boolean(visibleError)}
                  aria-describedby={visibleError ? errorId : undefined}
                />
                <button
                  type="button"
                  className="uc-login-reveal"
                  onClick={() => setShowPassword((visible) => !visible)}
                  aria-label={showPassword ? "隐藏密码" : "显示密码"}
                  aria-pressed={showPassword}
                  disabled={submitting}
                >
                  {showPassword ? "隐藏" : "显示"}
                </button>
              </div>

              {visibleError && (
                <div className="uc-login-error" id={errorId} role="alert" aria-live="assertive">
                  <span aria-hidden="true">!</span>
                  <p>{visibleError}</p>
                </div>
              )}

              <button
                type="submit"
                className="uc-login-submit"
                disabled={submitting || !username.trim() || !password}
              >
                {submitting ? (
                  <><i className="uc-login-spinner" aria-hidden="true" />正在验证身份…</>
                ) : (
                  <>进入控制台<span aria-hidden="true">→</span></>
                )}
              </button>
            </form>

            <p className="uc-login-note">
              <span aria-hidden="true">◇</span>
              凭据仅提交给 Dashboard API 校验。登录成功后，浏览器保存有期限的会话令牌，不保存密码。
            </p>
            <div className="uc-login-panelfoot">
              <span>UC / DASHBOARD</span>
              <span>SESSION · SIGNED</span>
              <span>v0.2.1</span>
            </div>
          </section>
        </section>
        <p className="uc-login-caption">
          ULTIMATE AGENTS <i aria-hidden="true">·</i> COMMAND CENTER <i aria-hidden="true">·</i> PROTECTED OPERATOR SURFACE
        </p>
      </main>
    </div>
  );
}
