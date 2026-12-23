// 文件用途：驱动聊天、认证、知识库和文档任务页面，管理持久回答的订阅与恢复。

const { createApp } = Vue;

createApp({
    // 初始化聊天、认证、知识库和文档任务所需的页面状态。
    data() {
        return {
            // 按稳定消息编号维护视图，恢复订阅时更新对应助手对象。
            messages: [],
            userInput: '',
            isLoading: false,
            activeNav: 'newChat',
            // 仅控制浏览器订阅连接；主动停止生成另调取消接口。
            abortController: null,
            // 每次切换或清空视图递增，旧异步结果必须核对该代次。
            chatViewEpoch: 0,
            // 后端持久生成任务编号，用于断线重连与主动停止。
            activeRunId: '',
            // 任务编号尚未到达时暂存停止意图，收到编号后补发取消。
            stopRequested: false,
            replyConnectionMessage: '',
            sessionId: 'session_' + Date.now(),
            sessions: [],
            showHistorySidebar: false,
            isComposing: false,
            documents: [],
            // 按文档编号缓存已展开的版本历史。
            documentVersions: {},
            documentsLoading: false,
            selectedFile: null,
            isUploading: false,
            uploadProgress: '',
            uploadSteps: [],
            uploadProgressCollapsed: false,
            activeUploadJobId: '',
            // 当前上传索引任务的后续轮询计时器。
            uploadPollTimer: null,
            // 按文件名保存文档行内删除状态，避免不同任务互相覆盖。
            deleteJobs: {},
            // 每个文档独立持有删除轮询计时器。
            deletePollTimers: {},
            // 删除完成后延迟移除摘要卡片的计时器。
            deleteRemoveTimers: {},
            // 访问令牌仅放内存，刷新凭据由浏览器受限 Cookie 管理。
            token: '',
            authReady: false,
            // 认证状态改变时递增，阻止旧请求恢复已退出的账号。
            authEpoch: 0,
            // 同一页面的并发请求共享一次刷新，避免重复轮换凭据。
            refreshPromise: null,
            authStorageHandler: null,
            knowledgeBases: [],
            // 文档列表、上传与聊天检索使用的当前知识库。
            selectedKnowledgeBaseId: 'kb_default',
            knowledgeBaseName: '',
            memberUsername: '',
            memberRole: 'reader',
            members: [],
            webResearch: false,
            webAvailable: false,
            currentUser: null,
            authMode: 'login',
            authForm: {
                username: '',
                password: '',
                role: 'user',
                admin_code: ''
            },
            authLoading: false
        };
    },
    computed: {
        // 只有访问令牌与用户资料同时存在时才视为已登录。
        isAuthenticated() {
            return !!this.token && !!this.currentUser;
        },
        // 查找当前选中的知识库对象。
        selectedKnowledgeBase() { return this.knowledgeBases.find(/* 按编号匹配当前选中的知识库。 */ kb => kb.id === this.selectedKnowledgeBaseId); },
        // 根据后端返回的维护能力决定是否显示文档管理操作。
        canManageDocuments() { return !!this.selectedKnowledgeBase?.can_write; },
        // 判断当前用户是否具有管理员角色。
        isAdmin() {
            return this.currentUser?.role === 'admin';
        }
    },
    // 初始化渲染器与跨标签页事件，恢复登录状态和上次会话。
    async mounted() {
        this.configureMarked();
        localStorage.removeItem('accessToken');
        this.authStorageHandler = /* 收到其他标签页的退出通知时清空本页认证状态。 */ (event) => {
            if (event.key === 'supermew.logout' && event.newValue) this.clearAuthState();
        };
        window.addEventListener('storage', this.authStorageHandler);
        try {
            if (localStorage.getItem('supermew.logout')) {
                await this.withAuthLock(/* 取得认证锁后补发尚未完成的退出请求。 */ async () => {
                    const response = await fetch('/auth/logout', {method:'POST', credentials:'include'});
                    if (response.ok) localStorage.removeItem('supermew.logout');
                });
            } else {
                await this.refreshSession();
                await this.loadKnowledgeBases();
                await this.restoreSession();
            }
        } catch (_) {
            this.clearAuthState();
        } finally {
            this.authReady = true;
        }
    },
    // 移除事件监听、断开回答订阅并清理轮询和延迟任务。
    beforeUnmount() {
        this.detachReply();
        window.removeEventListener('storage', this.authStorageHandler);
        this.stopUploadJobPolling();
        this.stopAllDeleteJobPolling();
        Object.values(this.deleteRemoveTimers).forEach(/* 清除每个文档的延迟移除计时器。 */ timer => clearTimeout(timer));
    },
    methods: {
        // 配置代码高亮与 Markdown 解析规则。
        configureMarked() {
            marked.setOptions({
                // 按可识别语言高亮代码，未知语言按纯文本处理。
                highlight: function(code, lang) {
                    const language = hljs.getLanguage(lang) ? lang : 'plaintext';
                    return hljs.highlight(code, { language }).value;
                },
                langPrefix: 'hljs language-',
                breaks: true,
                gfm: true
            });
        },

        // 解析并净化回答内容，限制可用标签和外链协议。
        parseMarkdown(text) {
            if (!window.DOMPurify) return this.escapeHtml(text);
            const html = DOMPurify.sanitize(marked.parse(text), {
                USE_PROFILES: {html: true}, FORBID_TAGS: ['style','form','input','button','iframe','img'],
                FORBID_ATTR: ['style'], SANITIZE_NAMED_PROPS: true
            });
            const template = document.createElement('template');
            template.innerHTML = html;
            template.content.querySelectorAll('a').forEach(/* 移除不允许的链接协议，并设置安全的新窗口打开属性。 */ link => {
                const raw = link.getAttribute('href') || '';
                if (!/^https?:\/\//i.test(raw)) link.removeAttribute('href');
                link.setAttribute('rel','noopener noreferrer');
                link.setAttribute('target','_blank');
            });
            return template.innerHTML;
        },

        // 将输入作为纯文本写入临时元素，得到安全的转义结果。
        escapeHtml(text) {
            const div = document.createElement('div');
            div.textContent = text;
            return div.innerHTML;
        },

        // 合并请求头，并在已有登录令牌时附加认证头。
        authHeaders(extra = {}) {
            const headers = { ...extra };
            if (this.token) {
                headers.Authorization = `Bearer ${this.token}`;
            }
            return headers;
        },

        // 通过浏览器跨标签页锁串行执行凭据变更，缺少锁接口时直接执行。
        withAuthLock(task) {
            return navigator.locks ? navigator.locks.request('supermew-browser-auth', task) : task();
        },

        // 复用同一刷新请求，并用认证代次阻止退出后的迟到结果恢复登录。
        refreshSession() {
            if (this.refreshPromise) return this.refreshPromise;
            const epoch = this.authEpoch;
            const expected = this.currentUser?.username;
            this.refreshPromise = this.withAuthLock(/* 在认证锁内刷新凭据，接纳结果前再次核对认证代次与用户。 */ async () => {
                if (epoch !== this.authEpoch || localStorage.getItem('supermew.logout')) throw new Error('登录状态已变化');
                const response = await fetch('/auth/refresh', {method:'POST', credentials:'include'});
                const data = await response.json().catch(/* 响应不是有效结构化数据时返回空对象，交由状态码判断失败。 */ () => ({}));
                if (!response.ok || epoch !== this.authEpoch || localStorage.getItem('supermew.logout') || (expected && expected !== data.username)) throw new Error('请重新登录');
                this.token = data.access_token;
                this.currentUser = {username:data.username, role:data.role};
                return data;
            }).finally(/* 刷新无论成功或失败均释放共享请求引用。 */ () => { this.refreshPromise = null; });
            return this.refreshPromise;
        },

        // 发送认证请求，遇到未授权时共享刷新并最多重试一次。
        async authFetch(url, options = {}) {
            const epoch = this.authEpoch;
            const username = this.currentUser?.username;
            const initialToken = this.token;
            const send = /* 使用最新令牌和相同业务参数发送一次请求。 */ () => fetch(url, {...options, credentials:'include', headers:this.authHeaders(options.headers || {})});
            let response = await send();
            if (epoch !== this.authEpoch || (username && username !== this.currentUser?.username)) throw new Error('登录状态已变化');
            if (response.status === 401) {
                try {
                    if (epoch !== this.authEpoch) throw new Error('登录状态已变化');
                    if (this.token === initialToken) await this.refreshSession();
                    if (epoch !== this.authEpoch || (username && this.currentUser?.username !== username)) throw new Error('登录状态已变化');
                    response = await send();
                    if (epoch !== this.authEpoch || (username && username !== this.currentUser?.username)) throw new Error('登录状态已变化');
                    if (response.status === 401) throw new Error('登录已过期');
                } catch (error) {
                    if (epoch === this.authEpoch) this.clearAuthState();
                    throw new Error('登录已过期，请重新登录');
                }
            }
            return response;
        },

        // 获取可访问知识库列表，并修正失效的选中项。
        async loadKnowledgeBases() {
            const response = await this.authFetch('/knowledge-bases');
            if (!response.ok) throw new Error('知识库加载失败');
            this.knowledgeBases = (await response.json()).knowledge_bases;
            if (!this.knowledgeBases.some(/* 检查原先选中的知识库是否仍在授权列表中。 */ kb => kb.id === this.selectedKnowledgeBaseId)) this.selectedKnowledgeBaseId = this.knowledgeBases[0]?.id || '';
            const status = await this.authFetch('/knowledge-bases/capabilities/web');
            this.webAvailable = status.ok && (await status.json()).enabled;
        },

        // 提交知识库创建请求并刷新列表。
        async createKnowledgeBase() {
            if (!this.knowledgeBaseName.trim()) return;
            const response = await this.authFetch('/knowledge-bases', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name:this.knowledgeBaseName.trim()})});
            if (!response.ok) { alert('知识库创建失败'); return; }
            this.selectedKnowledgeBaseId = (await response.json()).id;
            this.knowledgeBaseName = '';
            await this.loadKnowledgeBases();
            this.changeKnowledgeBase();
        },

        // 切换知识库时停止旧任务轮询并清空文档视图。
        changeKnowledgeBase() {
            this.stopUploadJobPolling();
            this.stopAllDeleteJobPolling();
            Object.values(this.deleteRemoveTimers).forEach(/* 清理旧知识库各文档的延迟移除任务。 */ timer => clearTimeout(timer));
            this.deleteRemoveTimers = {};
            this.deleteJobs = {};
            this.selectedFile = null;
            this.handleNewChat();
            this.documents = [];
            this.documentVersions = {};
            this.members = [];
        },

        // 按需展开或收起文档版本历史。
        async toggleVersions(doc) {
            if (this.documentVersions[doc.document_id]) { delete this.documentVersions[doc.document_id]; return; }
            const response = await this.authFetch('/documents/by-id/'+encodeURIComponent(doc.document_id)+'/versions');
            if (response.ok) this.documentVersions[doc.document_id] = (await response.json()).versions;
        },

        // 将版本状态映射为中文展示文案。
        versionLabel(status) {
            return ({published:'已发布',superseded:'已被替换',pending:'等待处理',building:'构建中',failed:'失败',retired:'已退役',cleaned:'已清理'})[status] || status;
        },

        // 新增或撤销知识库成员授权，并更新成员列表。
        async updateMember(remove=false) {
            if (!this.memberUsername.trim()) return;
            const response = await this.authFetch('/knowledge-bases/'+encodeURIComponent(this.selectedKnowledgeBaseId)+'/members', {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify({username:this.memberUsername.trim(),role:remove?null:'reader'})});
            const data = await response.json().catch(/* 容忍错误响应缺少结构化正文。 */ () => ({}));
            if (!response.ok) { alert(data.detail || '授权失败'); return; }
            const members = await this.authFetch('/knowledge-bases/'+encodeURIComponent(this.selectedKnowledgeBaseId)+'/members');
            if (members.ok) this.members = (await members.json()).members;
            this.memberUsername = '';
        },

        // 查询当前登录用户资料并处理登录失效。
        async fetchMe() {
            const response = await this.authFetch('/auth/me');
            if (!response.ok) {
                throw new Error('认证失败');
            }
            this.currentUser = await response.json();
        },

        // 提交登录或注册表单，串行更新凭据后恢复业务页面。
        async handleAuthSubmit() {
            if (this.authLoading) return;
            const username = this.authForm.username.trim();
            const password = this.authForm.password.trim();
            if (!username || !password) {
                alert('用户名和密码不能为空');
                return;
            }

            this.authLoading = true;
            try {
                const endpoint = this.authMode === 'login' ? '/auth/login' : '/auth/register';
                const payload = {
                    username,
                    password
                };
                if (this.authMode === 'register') {
                    payload.role = this.authForm.role;
                    payload.admin_code = this.authForm.admin_code || null;
                }

                if (this.refreshPromise) await this.refreshPromise.catch(/* 等待旧刷新结束时忽略其失败，继续本次显式登录。 */ () => {});
                this.authEpoch++;
                const response = await this.withAuthLock(/* 在跨标签页认证锁内提交登录或注册请求。 */ () => fetch(endpoint, {
                    credentials: 'include',
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                }));

                const data = await response.json().catch(/* 响应无法解析时使用空错误负载。 */ () => ({}));
                if (!response.ok) {
                    throw new Error(data.detail || '认证失败');
                }

                this.token = data.access_token;
                this.currentUser = { username: data.username, role: data.role };
                localStorage.removeItem('supermew.logout');
                await this.loadKnowledgeBases();
                this.authForm.password = '';
                this.authForm.admin_code = '';
                if (!await this.restoreSession()) this.handleNewChat();
            } catch (error) {
                alert(error.message);
            } finally {
                this.authLoading = false;
            }
        },

        // 等待正在进行的刷新后执行退出，并通知其他标签页。
        async handleLogout() {
            this.authEpoch++;
            localStorage.setItem('supermew.logout', String(Date.now()));
            this.clearAuthState();
            if (this.refreshPromise) await this.refreshPromise.catch(/* 退出前等待旧刷新收尾，忽略已失效刷新产生的错误。 */ () => {});
            try {
                await this.withAuthLock(/* 串行提交退出并清理跨标签页退出标记。 */ async () => {
                    const response = await fetch('/auth/logout', {method:'POST',credentials:'include'});
                    if (response.ok) localStorage.removeItem('supermew.logout');
                });
            } catch (_) {}
        },

        // 清空登录及业务状态，停止旧会话订阅和文档任务轮询。
        clearAuthState() {
            this.detachReply();
            this.authEpoch++;
            this.token = '';
            this.currentUser = null;
            this.messages = [];
            this.sessions = [];
            this.documents = [];
            this.documentVersions = {};
            this.members = [];
            this.selectedFile = null;
            this.selectedKnowledgeBaseId = '';
            this.uploadSteps = [];
            this.uploadProgress = '';
            this.isUploading = false;
            this.isLoading = false;
            this.webResearch = false;
            this.webAvailable = false;
            this.authForm.username = '';
            this.authForm.password = '';
            this.authForm.admin_code = '';
            this.activeNav = 'newChat';
            this.showHistorySidebar = false;
            if (this.abortController) this.abortController.abort();
            this.stopUploadJobPolling();
            this.stopAllDeleteJobPolling();
            Object.values(this.deleteRemoveTimers).forEach(/* 清空认证状态时取消所有文档延迟移除任务。 */ timer => clearTimeout(timer));
            this.deleteRemoveTimers = {};
            this.deleteJobs = {};
            this.knowledgeBases = [];
        },

        // 标记中文输入法正在组词，避免回车误发送。
        handleCompositionStart() {
            this.isComposing = true;
        },

        // 结束输入法组词状态。
        handleCompositionEnd() {
            this.isComposing = false;
        },

        // 按输入法状态和组合按键决定发送消息或保留换行。
        handleKeyDown(event) {
            if (event.key === 'Enter' && !event.shiftKey && !this.isComposing) {
                event.preventDefault();
                this.handleSend();
            }
        },

        // 生成当前用户独立的最近会话存储键。
        sessionStorageKey() {
            return 'supermew.session:' + this.currentUser.username;
        },

        // 保存当前用户最近访问的会话编号。
        rememberSession() {
            if (this.currentUser) sessionStorage.setItem(this.sessionStorageKey(), this.sessionId);
        },

        // 从当前用户的本地记录恢复上次访问的会话。
        async restoreSession() {
            if (!this.currentUser) return false;
            const id = sessionStorage.getItem(this.sessionStorageKey());
            if (!id) return false;
            await this.loadSession(id);
            return true;
        },

        // 递增页面代次并中止当前订阅，使旧连接失去更新页面的资格。
        detachReply() {
            this.chatViewEpoch++;
            if (this.abortController) this.abortController.abort();
            this.abortController = null;
            this.activeRunId = '';
            this.stopRequested = false;
            this.isLoading = false;
            this.replyConnectionMessage = '';
        },

        // 同时校验登录、会话编号和页面代次，阻止旧流写入其他视图。
        replyIsCurrent(sessionId, epoch) {
            return this.isAuthenticated && this.sessionId === sessionId && this.chatViewEpoch === epoch;
        },

        // 将运行、停止、中断和失败状态转换为展示文案。
        generationLabel(status) {
            return ({running:'正在生成…',cancelled:'已停止生成',interrupted:'生成已中断',failed:'生成失败'})[status] || '';
        },

        // 向后端主动取消生成；请求失败时保留可重试提示。
        async handleStop() {
            const epoch = this.chatViewEpoch, sessionId = this.sessionId;
            this.stopRequested = true;
            if (!this.activeRunId) return;
            try {
                const response = await this.authFetch('/chat/runs/'+encodeURIComponent(this.activeRunId)+'/cancel', {method:'POST'});
                if (!response.ok) throw new Error('停止请求失败');
                if (this.replyIsCurrent(sessionId,epoch)) this.stopRequested = false;
            } catch (error) {
                if (this.replyIsCurrent(sessionId,epoch)) this.replyConnectionMessage = error.message + '，网络恢复后可重试';
            }
        },

        // 逐段解析服务端事件，仅更新仍属于本会话和页面代次的助手消息。
        async consumeReply(response, bot, sessionId, epoch, resume) {
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '', completed = false;
            try {
                while (this.replyIsCurrent(sessionId, epoch)) {
                    const {done,value} = await reader.read();
                    if (done) break;
                    if (!this.replyIsCurrent(sessionId, epoch)) return;
                    buffer += decoder.decode(value,{stream:true});
                    let boundary;
                    while ((boundary = buffer.indexOf('\n\n')) !== -1) {
                        const raw = buffer.slice(0,boundary);
                        buffer = buffer.slice(boundary+2);
                        if (!raw.startsWith('data: ')) continue;
                        if (raw.slice(6) === '[DONE]') { completed = true; continue; }
                        const data = JSON.parse(raw.slice(6));
                        if (data.type === 'run') {
                            bot.runId = data.run_id;
                            bot.id = data.assistant_message_id;
                            this.activeRunId = data.run_id;
                            if (resume) bot.ragSteps = [];
                            if (this.stopRequested) await this.handleStop();
                        } else if (data.type === 'content' || data.type === 'replace') {
                            bot.text = data.type === 'replace' ? data.content : bot.text + data.content;
                            bot.isThinking = !bot.text;
                        } else if (data.type === 'rag_step') {
                            bot.ragSteps.push(data.step);
                        } else if (data.type === 'trace') {
                            bot.ragTrace = data.rag_trace;
                        } else if (data.type === 'error') {
                            bot.generationError = data.content;
                        } else if (data.type === 'status') {
                            bot.generationStatus = data.status;
                            bot.isThinking = false;
                        }
                    }
                    this.$nextTick(/* 等待本次消息渲染完成后滚动到底部。 */ () => this.scrollToBottom());
                }
                if (!completed && this.replyIsCurrent(sessionId,epoch)) throw new Error('连接已断开');
            } finally {
                await reader.cancel().catch(/* 关闭订阅读取器时忽略重复取消产生的异常。 */ ()=>{});
                reader.releaseLock();
            }
        },

        // 订阅或恢复持久生成任务，遇到临时断线时退避重连。
        async followReply(bot, sessionId, epoch, openInitial=null) {
            let retries = 0;
            try {
                while (this.replyIsCurrent(sessionId,epoch)) {
                    this.abortController = new AbortController();
                    try {
                        const resume = !!this.activeRunId;
                        const response = resume
                            ? await this.authFetch('/chat/runs/'+encodeURIComponent(this.activeRunId)+'/events',{signal:this.abortController.signal})
                            : await openInitial(this.abortController.signal);
                        if (!response.ok) {
                            const data = await response.json().catch(/* 无法解析恢复失败响应时保留空负载供状态码处理。 */ ()=>({}));
                            const error = new Error(data.detail || `HTTP ${response.status}`);
                            error.status = response.status;
                            throw error;
                        }
                        this.replyConnectionMessage = '';
                        await this.consumeReply(response,bot,sessionId,epoch,resume);
                        break;
                    } catch (error) {
                        if (!this.replyIsCurrent(sessionId,epoch) || error.name === 'AbortError') return;
                        if (error.status && error.status < 500) {
                            if (error.status === 409) {
                                await this.loadSession(sessionId);
                                return;
                            }
                            bot.isThinking = false;
                            bot.generationStatus = 'failed';
                            bot.generationError = error.message;
                            if (!bot.text) bot.text = error.message;
                            break;
                        }
                        this.replyConnectionMessage = '连接中断，正在恢复回答…';
                        await new Promise(/* 按递增且有上限的延迟等待下一次重连。 */ resolve=>setTimeout(resolve,Math.min(++retries*1000,5000)));
                    }
                }
            } finally {
                if (this.replyIsCurrent(sessionId,epoch)) {
                    this.isLoading = false;
                    this.abortController = null;
                    this.activeRunId = '';
                    this.replyConnectionMessage = '';
                }
            }
        },

        // 创建本轮用户与助手消息，并用幂等请求编号提交流式生成。
        async handleSend() {
            if (!this.isAuthenticated) { alert('请先登录'); return; }
            const text = this.userInput.trim();
            if (!text || this.isLoading || this.isComposing) return;
            const sessionId = this.sessionId, epoch = this.chatViewEpoch;
            const requestId = crypto.randomUUID();
            this.rememberSession();
            this.messages.push({text,isUser:true},{text:'',isUser:false,isThinking:true,ragTrace:null,ragSteps:[],generationStatus:'running',generationError:null});
            const bot = this.messages[this.messages.length-1];
            this.userInput = '';
            this.isLoading = true;
            this.stopRequested = false;
            this.$nextTick(/* 消息渲染后重置输入框高度并滚动到新消息。 */ ()=>{this.resetTextareaHeight();this.scrollToBottom();});
            const payload = JSON.stringify({message:text,session_id:sessionId,request_id:requestId,knowledge_base_ids:this.selectedKnowledgeBaseId?[this.selectedKnowledgeBaseId]:[],web_research:this.webResearch});
            await this.followReply(bot,sessionId,epoch,/* 用本轮固定请求内容与取消信号打开初始生成订阅。 */ signal=>this.authFetch('/chat/stream',{method:'POST',headers:{'Content-Type':'application/json'},body:payload,signal}));
        },

        // 根据输入内容高度调整文本框尺寸。
        autoResize(event) {
            const textarea = event.target;
            textarea.style.height = 'auto';
            textarea.style.height = textarea.scrollHeight + 'px';
        },

        // 发送或切换会话后重置输入框高度。
        resetTextareaHeight() {
            if (this.$refs.textarea) {
                this.$refs.textarea.style.height = 'auto';
            }
        },

        // 将消息列表滚动到最新内容。
        scrollToBottom() {
            if (this.$refs.chatContainer) {
                this.$refs.chatContainer.scrollTop = this.$refs.chatContainer.scrollHeight;
            }
        },

        // 断开旧订阅并创建新的本地会话。
        handleNewChat() {
            if (!this.isAuthenticated) return;
            this.detachReply();
            this.messages = [];
            this.sessionId = 'session_' + crypto.randomUUID();
            this.rememberSession();
            this.activeNav = 'newChat';
            this.showHistorySidebar = false;
        },

        // 清理当前聊天视图并重置输入状态。
        handleClearChat() {
            if (confirm('确定要清空当前对话吗？喵？')) {
                this.messages = [];
            }
        },

        // 切换历史侧栏并读取当前用户的会话列表。
        async handleHistory() {
            if (!this.isAuthenticated) return;
            this.activeNav = 'history';
            this.showHistorySidebar = true;
            try {
                const response = await this.authFetch('/sessions');
                if (!response.ok) {
                    throw new Error('Failed to load sessions');
                }
                const data = await response.json();
                this.sessions = data.sessions;
            } catch (error) {
                alert('加载历史记录失败：' + error.message);
            }
        },

        // 读取稳定消息编号和生成状态，必要时重新订阅尚在运行的回答。
        async loadSession(sessionId) {
            this.detachReply();
            this.sessionId = sessionId;
            this.rememberSession();
            const epoch = this.chatViewEpoch;
            this.messages = [];
            this.showHistorySidebar = false;
            this.activeNav = 'newChat';
            try {
                const response = await this.authFetch('/sessions/'+encodeURIComponent(sessionId));
                if (!response.ok) throw new Error('加载会话失败');
                const data = await response.json();
                if (!this.replyIsCurrent(sessionId,epoch)) return;
                this.messages = data.messages.map(/* 把后端持久消息映射为前端视图，保留稳定编号和任务状态。 */ msg=>({id:msg.id,text:msg.content,isUser:msg.type==='human',ragTrace:msg.rag_trace||null,ragSteps:msg.rag_steps||[],runId:msg.run_id,generationStatus:msg.generation_status,generationError:msg.generation_error,isThinking:msg.generation_status==='running'&&!msg.content}));
                if (data.active_run) {
                    const run = data.active_run;
                    const bot = this.messages.find(/* 按稳定助手消息编号定位需要恢复的回答。 */ msg=>msg.id===run.assistant_message_id);
                    if (bot) {
                        this.activeRunId = run.run_id;
                        this.isLoading = true;
                        if (run.knowledge_base_ids?.length === 1 && this.knowledgeBases.some(/* 恢复任务选项前确认知识库仍在当前授权列表中。 */ kb=>kb.id===run.knowledge_base_ids[0])) this.selectedKnowledgeBaseId=run.knowledge_base_ids[0];
                        this.webResearch = !!run.web_research;
                        this.followReply(bot,sessionId,epoch);
                    }
                }
                this.$nextTick(/* 会话消息渲染后定位到最新内容。 */ ()=>this.scrollToBottom());
            } catch(error) {
                if (this.replyIsCurrent(sessionId,epoch)) alert('加载会话失败：'+error.message);
            }
        },

        // 删除指定历史会话，并同步当前视图和本地会话记录。
        async deleteSession(sessionId) {
            if (!confirm(`确定要删除会话 "${sessionId}" 吗？`)) {
                return;
            }

            try {
                const response = await this.authFetch(`/sessions/${encodeURIComponent(sessionId)}`, {
                    method: 'DELETE'
                });

                const payload = await response.json().catch(/* 删除失败响应无法解析时使用空错误负载。 */ () => ({}));
                if (!response.ok) {
                    throw new Error(payload.detail || 'Delete failed');
                }

                this.sessions = this.sessions.filter(/* 从历史列表移除刚删除的会话。 */ s => s.session_id !== sessionId);

                if (this.sessionId === sessionId) {
                    this.handleNewChat();
                }

                if (payload.message) {
                    alert(payload.message);
                }
            } catch (error) {
                alert('删除会话失败：' + error.message);
            }
        },

        // 切换设置视图并加载文档及成员数据。
        async handleSettings() {
            if (!this.isAdmin) {
                alert('仅管理员可访问文档管理');
                return;
            }
            this.activeNav = 'settings';
            this.showHistorySidebar = false;
            const kbId = this.selectedKnowledgeBaseId;
            await this.loadDocuments();
            const response = await this.authFetch('/knowledge-bases/'+encodeURIComponent(kbId)+'/members');
            if (response.ok) {
                const data = await response.json();
                if (kbId === this.selectedKnowledgeBaseId) this.members = data.members;
            }
        },

        // 合并后端列表与本地删除卡片，保留尚在展示的任务摘要。
        mergeDocumentsWithActiveDeletes(nextDocuments) {
            const merged = Array.isArray(nextDocuments) ? [...nextDocuments] : [];
            Object.keys(this.deleteJobs).forEach(/* 逐个合并本地正在展示的文档删除卡片。 */ filename => {
                const job = this.deleteJobs[filename];
                if (!job || job.status === 'failed') return;
                const exists = merged.some(/* 检查后端新列表是否仍含该文档。 */ doc => doc.filename === filename);
                if (!exists) {
                    const currentDoc = this.documents.find(/* 查找待保留卡片对应的旧文档信息。 */ doc => doc.filename === filename);
                    if (currentDoc) {
                        merged.push(currentDoc);
                    }
                }
            });
            return merged;
        },

        // 加载当前知识库文档，并恢复未完成任务的轮询。
        async loadDocuments() {
            const kbId = this.selectedKnowledgeBaseId;
            this.documentsLoading = true;
            try {
                const response = await this.authFetch('/documents?knowledge_base_id='+encodeURIComponent(kbId));
                if (!response.ok) {
                    const data = await response.json().catch(/* 列表错误响应缺少结构化正文时返回空对象。 */ () => ({}));
                    throw new Error(data.detail || 'Failed to load documents');
                }
                const data = await response.json();
                if (kbId !== this.selectedKnowledgeBaseId) return;
                this.documents = this.mergeDocumentsWithActiveDeletes(data.documents);
                const pending = this.documents.find(/* 查找需要恢复索引轮询的未完成文档。 */ doc => doc.pending_job_id);
                if (pending && !this.uploadPollTimer) {
                    this.isUploading = true;
                    this.startUploadJobPolling(pending.pending_job_id);
                }
            } catch (error) {
                alert('加载文档列表失败：' + error.message);
            } finally {
                this.documentsLoading = false;
            }
        },

        // 接收文件选择结果并重置上传展示状态。
        handleFileSelect(event) {
            const files = event.target.files;
            if (files && files.length > 0) {
                this.selectedFile = files[0];
                this.uploadProgress = '';
                this.uploadSteps = this.createUploadSteps();
                this.uploadProgressCollapsed = false;
                this.activeUploadJobId = '';
            }
        },

        // 创建与后端索引阶段对应的初始上传进度步骤。
        createUploadSteps() {
            return [
                { key: 'upload', label: '文档上传', percent: 0, status: 'pending', message: '' },
                { key: 'parse', label: '解析与分块', percent: 0, status: 'pending', message: '' },
                { key: 'parent_store', label: '父级分块入库', percent: 0, status: 'pending', message: '' },
                { key: 'vector_store', label: '向量化入库', percent: 0, status: 'pending', message: '' },
                { key: 'verify', label: '索引完整性校验', percent: 0, status: 'pending', message: '' },
                { key: 'publish', label: '原子发布新版本', percent: 0, status: 'pending', message: '' },
            ];
        },

        // 按步骤键更新上传进度、状态与说明。
        updateUploadStep(key, percent, status = 'running', message = '') {
            if (!this.uploadSteps.length) {
                this.uploadSteps = this.createUploadSteps();
            }
            const idx = this.uploadSteps.findIndex(/* 按步骤键找到待更新的上传进度项。 */ step => step.key === key);
            if (idx === -1) return;
            this.uploadSteps[idx] = {
                ...this.uploadSteps[idx],
                percent: Math.max(0, Math.min(100, Math.round(percent || 0))),
                status,
                message
            };
        },

        // 通过可跟踪上传进度的请求提交文件，认证过期时允许刷新后重试。
        uploadFileWithProgress(file, retried=false) {
            const epoch = this.authEpoch;
            return new Promise(/* 封装带上传进度事件的请求，并统一完成或拒绝结果。 */ (resolve, reject) => {
                const xhr = new XMLHttpRequest();
                const formData = new FormData();
                formData.append('file', file);

                xhr.open('POST', '/documents/upload/async?knowledge_base_id='+encodeURIComponent(this.selectedKnowledgeBaseId));
                xhr.withCredentials = true;
                const headers = this.authHeaders();
                Object.entries(headers).forEach(/* 将认证和附加请求头写入上传请求。 */ ([key, value]) => xhr.setRequestHeader(key, value));

                xhr.upload.onprogress = /* 按已传输字节比例更新文件传输进度。 */ (event) => {
                    if (!event.lengthComputable) return;
                    const percent = Math.round((event.loaded / event.total) * 100);
                    this.updateUploadStep('upload', percent, 'running', `已上传 ${percent}%`);
                };

                xhr.onload = /* 处理上传响应，必要时刷新认证并重试一次。 */ async () => {
                    if (epoch !== this.authEpoch) { reject(new Error('登录状态已变化')); return; }
                    if (xhr.status === 401) {
                        if (!retried) {
                            try {
                                const username = this.currentUser?.username;
                                await this.refreshSession();
                                if (this.currentUser?.username !== username) throw new Error('登录状态已变化');
                                this.uploadFileWithProgress(file,true).then(resolve,reject);
                                return;
                            } catch (_) {}
                        }
                        this.clearAuthState();
                        reject(new Error('登录已过期，请重新登录'));
                        return;
                    }

                    let data = {};
                    try {
                        data = JSON.parse(xhr.responseText || '{}');
                    } catch (e) {
                        reject(new Error('上传响应解析失败'));
                        return;
                    }

                    if (xhr.status < 200 || xhr.status >= 300) {
                        reject(new Error(data.detail || `HTTP ${xhr.status}`));
                        return;
                    }

                    this.updateUploadStep('upload', 100, 'completed', '文档上传完成');
                    resolve(data);
                };

                xhr.onerror = /* 把网络错误转换为上传失败。 */ () => reject(new Error('上传请求失败'));
                xhr.onabort = /* 把主动中止转换为上传取消。 */ () => reject(new Error('上传已取消'));
                xhr.send(formData);
            });
        },

        // 将后端任务状态同步到上传卡片，成功后自动收起明细。
        syncUploadJob(job) {
            this.activeUploadJobId = job.job_id;
            this.uploadProgress = job.message || '';
            if (Array.isArray(job.steps)) {
                this.uploadSteps = job.steps.map(/* 把后端步骤复制为前端上传进度项。 */ step => ({
                    key: step.key,
                    label: step.label,
                    percent: step.percent,
                    status: step.status,
                    message: step.message || ''
                }));
            }
            // 入库成功后自动收起步骤明细，保留摘要供用户再次展开查看。
            if (job.status === 'completed') {
                this.uploadProgressCollapsed = true;
            }
        },

        // 切换上传进度明细的展开状态。
        toggleUploadProgressCollapsed() {
            this.uploadProgressCollapsed = !this.uploadProgressCollapsed;
        },

        // 停止当前上传任务的后续轮询。
        stopUploadJobPolling() {
            if (this.uploadPollTimer) {
                clearInterval(this.uploadPollTimer);
                this.uploadPollTimer = null;
            }
        },

        // 按任务编号轮询索引进度，终态时停止并更新文档列表。
        startUploadJobPolling(jobId) {
            this.stopUploadJobPolling();

            const poll = /* 读取一次上传任务状态，运行中时安排下一次轮询。 */ async () => {
                try {
                    const response = await this.authFetch(`/documents/upload/jobs/${encodeURIComponent(jobId)}`);
                    if (!response.ok) {
                        const error = await response.json().catch(/* 轮询失败且正文不可解析时保留空错误信息。 */ () => ({}));
                        throw new Error(error.detail || 'Failed to load upload job');
                    }

                    const job = await response.json();
                    this.syncUploadJob(job);

                    if (job.status === 'completed') {
                        this.stopUploadJobPolling();
                        this.isUploading = false;
                        this.selectedFile = null;
                        if (this.$refs.fileInput) {
                            this.$refs.fileInput.value = '';
                        }
                        await this.loadDocuments();
                    } else if (job.status === 'failed') {
                        this.stopUploadJobPolling();
                        this.isUploading = false;
                    }
                } catch (error) {
                    this.uploadProgress = '进度查询失败：' + error.message;
                    this.stopUploadJobPolling();
                    this.isUploading = false;
                }
            };

            poll();
            this.uploadPollTimer = setInterval(poll, 1000);
        },

        // 校验待上传文件，展示步骤并启动上传及索引进度跟踪。
        async uploadDocument() {
            if (!this.selectedFile) {
                alert('请先选择文件');
                return;
            }

            this.isUploading = true;
            this.uploadProgress = '正在上传...';
            this.uploadSteps = this.createUploadSteps();
            this.uploadProgressCollapsed = false;
            this.updateUploadStep('upload', 0, 'running', '准备上传');

            try {
                const data = await this.uploadFileWithProgress(this.selectedFile);
                this.uploadProgress = data.message;
                this.activeUploadJobId = data.job_id;
                this.startUploadJobPolling(data.job_id);
            } catch (error) {
                this.updateUploadStep('upload', 100, 'failed', error.message);
                this.uploadProgress = '上传失败：' + error.message;
                this.isUploading = false;
            }
        },

        // 创建删除流程的默认阶段列表。
        createDeleteSteps() {
            return [
                { key: 'cleanup', label: '退役版本与异步清理', percent: 0, status: 'pending', message: '' },
            ];
        },

        // 判断文档是否仍处于后台删除流程中。
        isDeletingDocument(filename) {
            const job = this.deleteJobs[filename];
            return job && job.status === 'running';
        },

        // 判断当前文档删除操作是否应锁定。
        isDeleteActionLocked(filename) {
            const job = this.deleteJobs[filename];
            return job && (job.status === 'running' || job.status === 'completed');
        },

        // 根据删除任务状态选择按钮图标。
        getDeleteButtonIcon(filename) {
            const job = this.deleteJobs[filename];
            if (job?.status === 'running') return 'fas fa-spinner fa-spin';
            if (job?.status === 'completed') return 'fas fa-check';
            return 'fas fa-trash';
        },

        // 更新指定文档的删除卡片，并保持页面响应式状态。
        setDeleteJob(filename, nextJob) {
            this.deleteJobs = {
                ...this.deleteJobs,
                [filename]: {
                    ...(this.deleteJobs[filename] || {}),
                    ...nextJob
                }
            };
        },

        // 将后端删除状态和步骤同步到对应文档卡片。
        syncDeleteJob(filename, job) {
            const current = this.deleteJobs[filename] || {};
            // 后端返回统一的步骤结构，前端只负责同步到当前文档行内卡片。
            this.setDeleteJob(filename, {
                jobId: job.job_id,
                status: job.status,
                message: job.message || '',
                collapsed: job.status === 'completed' ? true : Boolean(current.collapsed),
                steps: Array.isArray(job.steps) ? job.steps.map(/* 复制后端删除步骤，供文档行内进度展示。 */ step => ({
                    key: step.key,
                    label: step.label,
                    percent: step.percent,
                    status: step.status,
                    message: step.message || ''
                })) : this.createDeleteSteps()
            });
        },

        // 展开或收起指定文档的删除任务详情。
        toggleDeleteJobCollapsed(filename) {
            const job = this.deleteJobs[filename];
            if (!job) return;
            this.setDeleteJob(filename, { collapsed: !job.collapsed });
        },

        // 停止指定文档的删除状态轮询。
        stopDeleteJobPolling(filename) {
            const timer = this.deletePollTimers[filename];
            if (!timer) return;
            clearInterval(timer);
            const { [filename]: _removed, ...rest } = this.deletePollTimers;
            this.deletePollTimers = rest;
        },

        // 停止全部文档的删除任务轮询。
        stopAllDeleteJobPolling() {
            Object.keys(this.deletePollTimers).forEach(/* 逐个停止已有文档删除轮询。 */ filename => this.stopDeleteJobPolling(filename));
        },

        // 取消指定文档的延迟移除任务。
        clearDeleteRemovalTimer(filename) {
            const timer = this.deleteRemoveTimers[filename];
            if (!timer) return;
            clearTimeout(timer);
            const { [filename]: _removed, ...rest } = this.deleteRemoveTimers;
            this.deleteRemoveTimers = rest;
        },

        // 短暂保留成功摘要后移除已删除文档，并刷新列表。
        scheduleDeletedDocumentRemoval(filename) {
            this.clearDeleteRemovalTimer(filename);
            // 删除完成后先保留 3 秒摘要，再从当前列表移除并刷新后端状态。
            const timer = setTimeout(/* 摘要展示结束后移除文档卡片并同步后端列表。 */ async () => {
                this.documents = this.documents.filter(/* 从当前列表剔除已完成删除的文档。 */ doc => doc.filename !== filename);
                const { [filename]: _job, ...jobs } = this.deleteJobs;
                const { [filename]: _timer, ...timers } = this.deleteRemoveTimers;
                this.deleteJobs = jobs;
                this.deleteRemoveTimers = timers;
                await this.loadDocuments();
            }, 3000);
            this.deleteRemoveTimers = {
                ...this.deleteRemoveTimers,
                [filename]: timer
            };
        },

        // 轮询单个文档的删除任务，按终态更新或移除卡片。
        startDeleteJobPolling(filename, jobId) {
            this.stopDeleteJobPolling(filename);

            const poll = /* 读取一次删除任务状态，按终态停止或继续轮询。 */ async () => {
                try {
                    const response = await this.authFetch(`/documents/delete/jobs/${encodeURIComponent(jobId)}`);
                    if (!response.ok) {
                        const error = await response.json().catch(/* 删除轮询错误正文无法解析时返回空对象。 */ () => ({}));
                        throw new Error(error.detail || 'Failed to load delete job');
                    }

                    const job = await response.json();
                    this.syncDeleteJob(filename, job);

                    if (job.status === 'completed') {
                        this.stopDeleteJobPolling(filename);
                        this.scheduleDeletedDocumentRemoval(filename);
                    } else if (job.status === 'failed') {
                        this.stopDeleteJobPolling(filename);
                    }
                } catch (error) {
                    this.setDeleteJob(filename, {
                        status: 'failed',
                        message: '删除进度查询失败：' + error.message,
                        collapsed: false,
                        steps: this.deleteJobs[filename]?.steps || this.createDeleteSteps()
                    });
                    this.stopDeleteJobPolling(filename);
                }
            };

            poll();
            this.deletePollTimers = {
                ...this.deletePollTimers,
                [filename]: setInterval(poll, 1000)
            };
        },

        // 提交文档删除任务，建立行内进度并启动后台轮询。
        async deleteDocument(filename) {
            if (this.isDeletingDocument(filename)) {
                return;
            }
            if (!confirm(`确定要删除文档 "${filename}" 吗？这将同时删除 Milvus 中的所有相关向量。`)) {
                return;
            }

            this.clearDeleteRemovalTimer(filename);
            this.setDeleteJob(filename, {
                status: 'running',
                message: '正在提交删除任务...',
                collapsed: false,
                steps: this.createDeleteSteps().map(/* 复制默认删除步骤并设置提交中的初始状态。 */ step => (
                    step.key === 'prepare'
                        ? { ...step, percent: 1, status: 'running', message: '正在提交删除任务' }
                        : step
                ))
            });

            try {
                const response = await this.authFetch(`/documents/delete/async/${encodeURIComponent(filename)}?knowledge_base_id=${encodeURIComponent(this.selectedKnowledgeBaseId)}`, {
                    method: 'DELETE'
                });

                if (!response.ok) {
                    const error = await response.json().catch(/* 删除提交失败响应无法解析时使用空负载。 */ () => ({}));
                    throw new Error(error.detail || 'Delete failed');
                }

                const data = await response.json();
                this.setDeleteJob(filename, {
                    jobId: data.job_id,
                    status: 'running',
                    message: data.message || `正在删除 ${filename}`,
                    collapsed: false
                });
                this.startDeleteJobPolling(filename, data.job_id);

            } catch (error) {
                this.setDeleteJob(filename, {
                    status: 'failed',
                    message: '删除文档失败：' + error.message,
                    collapsed: false,
                    steps: this.deleteJobs[filename]?.steps || this.createDeleteSteps()
                });
            }
        },

        // 按文件类型选择对应的展示图标。
        getFileIcon(fileType) {
            if (fileType === 'PDF') {
                return 'fas fa-file-pdf';
            } else if (fileType === 'Word') {
                return 'fas fa-file-word';
            } else if (fileType === 'Excel') {
                return 'fas fa-file-excel';
            }
            return 'fas fa-file';
        }
    },
    watch: {
        messages: {
            // 消息变化后等待页面更新，再滚动到最新内容。
            handler() {
                this.$nextTick(/* 等待消息列表更新后调整滚动位置。 */ () => {
                    this.scrollToBottom();
                });
            },
            deep: true
        }
    }
}).mount('#app');
