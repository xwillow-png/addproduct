
    const params = new URLSearchParams(location.search);
    const productId = params.get("id");
    let currentMember = null;
    let product = null;
    let detailComments = [];
    let detailRiskOnly = false;
    let justOneImportProgress = null;
    let pendingJustOneProductId = null;
    let commentScreenshotPond = null;
    let purchaseProofPond = null;
    let pendingPurchaseProof = null;
    let surveyState = {};
    let currentSurvey = null;
    let pendingCompetitorProof = null;
    let surveyTransitionTimer = null;

    function escapeHTML(value) {
      return String(value ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" }[ch]));
    }
    function platformLabel(source) {
      return { douyin: "抖音", taobao: "淘宝", tmall: "天猫", jd: "京东" }[source] || "未知平台";
    }
    function brandName(p) {
      return p?.brand_name || "未知品牌";
    }
    function money(p) {
      if (!p) return "-";
      const min = p.min_price || "";
      const max = p.max_price || "";
      if (min && max && String(min) !== String(max)) return `¥${min}-${max}`;
      if (min || max) return `¥${min || max}`;
      return "价格待补";
    }
    function dateOnly(value) {
      if (!value) return "-";
      const date = new Date(value);
      if (Number.isNaN(date.getTime())) return String(value).slice(0, 10) || "-";
      return `${date.getFullYear()}年${String(date.getMonth() + 1).padStart(2, "0")}月${String(date.getDate()).padStart(2, "0")}日`;
    }
    function commentDateTime(value) {
      if (!value) return "-";
      const raw = String(value).trim();
      let date = new Date(raw);
      if (Number.isNaN(date.getTime())) date = new Date(raw.replace(" ", "T"));
      if (Number.isNaN(date.getTime())) return raw;
      return `${date.getFullYear()}/${String(date.getMonth() + 1).padStart(2, "0")}/${String(date.getDate()).padStart(2, "0")} ${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}:${String(date.getSeconds()).padStart(2, "0")}`;
    }
    function countBy(list, getter) {
      return list.reduce((acc, item) => {
        const key = getter(item) || "未知";
        acc[key] = (acc[key] || 0) + 1;
        return acc;
      }, {});
    }
    function pct(count, total) {
      if (!total) return 0;
      return Math.max(4, Math.round(count / total * 100));
    }
    function isRiskReview(comment) {
      const rank = Number(comment.rank_score) || 0;
      const riskWords = ["掉毛", "太小", "不好", "差", "薄", "破", "味道", "过敏", "漏", "假", "不值"];
      return (rank > 0 && rank <= 3) || riskWords.some(word => String(comment.content || "").includes(word));
    }
    function commentUserHTML(comment) {
      const name = escapeHTML(comment.user_name || "-");
      if (comment.screenshot_preview_url) {
        return `<a href="${escapeHTML(comment.screenshot_preview_url)}" target="_blank" rel="noreferrer">${name}</a>`;
      }
      return name;
    }
    function orderStatusLabel(status) {
      return {
        pending: "待审核",
        ai_passed: "AI初审通过",
        certified: "已认证",
        failed: "认证失败",
        duplicate_suspected: "疑似重复",
        cheat_suspected: "疑似作弊"
      }[status] || status || "-";
    }
    async function api(path, options = {}) {
      const resp = await fetch(path, {
        credentials: "include",
        headers: options.body && !(options.body instanceof FormData) ? { "Content-Type": "application/json" } : undefined,
        ...options
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.message || "请求失败");
      return data;
    }
    function requireMemberAction(statusId) {
      if (currentMember) return true;
      const el = document.getElementById(statusId);
      if (el) {
        el.textContent = "请先登录会员后再操作。";
        el.className = "status error";
      }
      openMemberLoginPrompt();
      return false;
    }
    function openMemberLoginPrompt() {
      document.getElementById("memberLoginPromptModal")?.classList.add("visible");
    }
    function closeMemberLoginPrompt() {
      document.getElementById("memberLoginPromptModal")?.classList.remove("visible");
    }
    function goMemberLogin() {
      closeMemberLoginPrompt();
      window.location.href = "/#member";
    }
    function renderPermissions() {
      const admin = currentMember && currentMember.role === "admin";
      document.querySelectorAll(".admin-only").forEach(el => el.classList.toggle("visible", !!admin));
    }
    async function loadMember() {
      try {
        const data = await api("/api/auth/me");
        currentMember = data.user || null;
      } catch {
        currentMember = null;
      }
      renderPermissions();
    }
    async function loadProduct() {
      if (!productId) throw new Error("缺少商品ID");
      const data = await api("/api/products");
      product = (data.products || []).find(p => String(p.product_id) === String(productId));
      if (!product) throw new Error("商品不存在");
      renderProduct();
      await loadDetailComments();
      await loadMyProductOrders();
      await loadProductSurvey();
      await loadJustOneImportProgress();
    }
    function imageHTML(p) {
      if (p.image_url) return `<img src="${escapeHTML(p.image_url)}" alt="${escapeHTML(p.title)}">`;
      return `<div class="placeholder-img">${escapeHTML((p.category || "产").slice(0, 1))}</div>`;
    }
    function renderProduct() {
      document.title = `${product.title} - 产品详情`;
      const productPlatform = platformLabel(product.source);
      document.getElementById("detailImage").innerHTML = imageHTML(product);
      document.getElementById("detailTitle").textContent = product.title;
      document.getElementById("detailPrice").textContent = money(product);
      renderLikeButton();
      document.getElementById("commentScreenshotTip").textContent =
        `上传这个${productPlatform}商品的评论。可以先点击打开链接，进入评论区页面截图后上传。上传后管理员识别会录入评价并计算贡献值。`;
      const commentLink = document.getElementById("openProductCommentLink");
      if (product.product_url) {
        commentLink.href = product.product_url;
        commentLink.textContent = `打开${productPlatform}商品链接`;
        commentLink.style.display = "inline-flex";
      } else {
        commentLink.style.display = "none";
      }
      document.getElementById("detailKv").innerHTML = [
        ["产品分类", product.category || "未分类"],
        ["品牌", brandName(product)],
        ["平台", platformLabel(product.source)],
        ["商品ID", product.product_id],
        ["店铺", product.shop_name || "-"],
        ["销量", product.sales_count ? Number(product.sales_count).toLocaleString("zh-CN") : "-"],
        ["商品链接", `<a href="${escapeHTML(product.product_url)}" target="_blank" rel="noreferrer">打开商品</a>`],
        ["更新时间", dateOnly(product.updated_at)]
      ].map(([k, v]) => `<div class="kv"><span>${k}</span><span>${v}</span></div>`).join("");
    }
    function renderLikeButton(animated = false) {
      const bottomButton = document.getElementById("bottomLikeBtn");
      const liked = !!Number(product?.liked_by_me);
      if (bottomButton) {
        bottomButton.classList.toggle("active", liked);
        bottomButton.querySelector("strong").textContent = liked ? "🌹" : "👋";
        bottomButton.querySelector("span").textContent = liked ? "已喜欢" : "喜欢吗";
      }
      if (animated) {
        bottomButton.classList.remove("like-pop");
        void bottomButton.offsetWidth;
        bottomButton.classList.add("like-pop");
      }
    }
    function showLikeAnimation(message) {
      const button = document.getElementById("bottomLikeBtn");
      button.querySelectorAll(".like-toast, .rose-float").forEach(el => el.remove());
      const toast = document.createElement("span");
      toast.className = "like-toast";
      toast.textContent = message;
      button.appendChild(toast);
      const rose = document.createElement("span");
      rose.className = "rose-float";
      rose.textContent = product?.liked_by_me ? "🌹" : "👋";
      button.appendChild(rose);
      setTimeout(() => {
        toast.remove();
        rose.remove();
      }, 1400);
    }
    async function toggleLikeCurrentProduct() {
      if (!product || !requireMemberAction("detailReviewStatus")) return;
      const nextLiked = !Number(product.liked_by_me);
      const button = document.getElementById("bottomLikeBtn");
      button.disabled = true;
      try {
        await api(`/api/products/${product.product_id}/like`, {
          method: "POST",
          body: JSON.stringify({ liked: nextLiked })
        });
        product.liked_by_me = nextLiked ? 1 : 0;
        renderLikeButton(true);
        showLikeAnimation(nextLiked ? "已喜欢这个产品" : "已取消喜欢");
      } catch (error) {
        document.getElementById("detailReviewStatus").textContent = error.message;
        document.getElementById("detailReviewStatus").className = "status error";
      } finally {
        button.disabled = false;
      }
    }
    async function deleteCurrentProduct() {
      if (!product || !currentMember || currentMember.role !== "admin") return;
      const ok = confirm(`确认删除这个商品吗？\n\n${product.title}\n\n删除后商品会从产品列表移除，相关评论、喜欢、反馈和截图记录会一并清理。`);
      if (!ok) return;
      const button = document.getElementById("deleteProductBtn");
      const status = document.getElementById("detailReviewStatus");
      button.disabled = true;
      status.textContent = "正在删除商品...";
      status.className = "status";
      try {
        await api(`/api/admin/products/${product.product_id}`, { method: "DELETE" });
        status.textContent = "商品已删除，正在返回产品列表。";
        status.className = "status ok";
        setTimeout(() => {
          window.location.href = "/#products";
        }, 600);
      } catch (error) {
        status.textContent = error.message;
        status.className = "status error";
        button.disabled = false;
      }
    }
    function setBottomSection(active) {
      const proofActive = active === "proof";
      const reviewActive = active === "review";
      document.getElementById("bottomProofBtn").classList.toggle("section-active", proofActive);
      document.getElementById("bottomReviewBtn").classList.toggle("section-active", reviewActive);
      document.getElementById("purchaseProofBox").style.display = proofActive ? "block" : "none";
      document.getElementById("commentScreenshotBox").style.display = reviewActive ? "block" : "none";
    }
    function togglePurchaseProofBox(forceOpen) {
      if (!requireMemberAction("purchaseProofStatus")) return;
      const box = document.getElementById("purchaseProofBox");
      const opening = typeof forceOpen === "boolean" ? forceOpen : box.style.display === "none";
      setBottomSection(opening ? "proof" : "");
      if (opening) {
        setTimeout(() => box.scrollIntoView({ behavior: "smooth", block: "center" }), 80);
      }
    }
    function openCommentScreenshotBox() {
      if (!requireMemberAction("commentScreenshotStatus")) return;
      setBottomSection("review");
      document.getElementById("commentScreenshotBox").scrollIntoView({ behavior: "smooth", block: "center" });
      const status = document.getElementById("commentScreenshotStatus");
      status.textContent = "请选择评论截图，确认预览无误后提交。";
      status.className = "status";
    }
    function resetPurchaseProofResult(message = "先选择截图，系统识别成功后再提交。") {
      pendingPurchaseProof = null;
      document.getElementById("submitPurchaseProofBtn").disabled = true;
      document.getElementById("purchaseProofResult").classList.remove("visible");
      document.getElementById("purchaseProofResult").innerHTML = "";
      const status = document.getElementById("purchaseProofStatus");
      status.textContent = message;
      status.className = "status";
    }
    function renderPurchaseProofResult(data) {
      const result = document.getElementById("purchaseProofResult");
      const matched = !!data.product_matched;
      result.innerHTML = `
        <strong>请确认识别结果是否正确</strong>
        <div>订单编号：${escapeHTML(data.order_no || "-")}</div>
        <div>实付款：¥${escapeHTML(data.purchase_amount || "0.00")}</div>
        <div>商品匹配：<span class="${matched ? "ok" : "bad"}">${matched ? "已匹配当前产品" : "未匹配当前产品"}</span></div>
        ${data.matched_keywords?.length ? `<div>匹配关键词：${escapeHTML(data.matched_keywords.join(" / "))}</div>` : ""}
      `;
      result.classList.add("visible");
    }
    async function analyzePurchaseProof(file) {
      if (!product || !requireMemberAction("purchaseProofStatus")) return;
      const status = document.getElementById("purchaseProofStatus");
      if (!file) {
        status.textContent = "请先上传带有订单编号的购买截图。";
        status.className = "status error";
        return;
      }
      pendingPurchaseProof = null;
      document.getElementById("submitPurchaseProofBtn").disabled = true;
      document.getElementById("purchaseProofResult").classList.remove("visible");
      const form = new FormData();
      form.append("proof", file);
      form.append("purchase_platform", product.source || "douyin");
      status.textContent = "正在识别订单编号、实付款和商品信息...";
      status.className = "status";
      try {
        const data = await api(`/api/products/${product.product_id}/purchase-proof`, { method: "POST", body: form });
        pendingPurchaseProof = data;
        renderPurchaseProofResult(data);
        document.getElementById("submitPurchaseProofBtn").disabled = false;
        status.textContent = "识别完成，请确认上方订单编号、实付款和商品匹配无误后提交。";
        status.className = "status ok";
      } catch (error) {
        status.textContent = error.message || "没有识别到订单编号，请上传带有订单编号的购买截图。";
        status.className = "status error";
      }
    }
    async function submitPurchaseProof() {
      if (!product || !requireMemberAction("purchaseProofStatus")) return;
      const status = document.getElementById("purchaseProofStatus");
      if (!pendingPurchaseProof) {
        status.textContent = "请先上传购买截图，等待 OCR 识别完成后再提交。";
        status.className = "status error";
        return;
      }
      document.getElementById("submitPurchaseProofBtn").disabled = true;
      status.textContent = "正在提交购买凭证，等待管理员审核...";
      status.className = "status";
      try {
        const data = await api(`/api/products/${product.product_id}/purchase-proof/confirm`, {
          method: "POST",
          body: JSON.stringify({
            order_no: pendingPurchaseProof.order_no,
            purchase_amount: pendingPurchaseProof.purchase_amount,
            proof_link: pendingPurchaseProof.proof_link,
            purchase_platform: product.source || "douyin"
          })
        });
        status.textContent = data.message || "购买凭证已提交，等待管理员审核。";
        status.className = "status ok";
        if (purchaseProofPond) purchaseProofPond.removeFiles();
        else document.getElementById("purchaseProofInput").value = "";
        resetPurchaseProofResult(status.textContent);
        status.className = "status ok";
        await loadMyProductOrders();
      } catch (error) {
        status.textContent = error.message;
        status.className = "status error";
        document.getElementById("submitPurchaseProofBtn").disabled = false;
      }
    }
    async function loadMyProductOrders() {
      const panel = document.getElementById("myProductOrdersPanel");
      const list = document.getElementById("myProductOrders");
      if (!currentMember || !product) {
        panel.style.display = "none";
        return;
      }
      try {
        const data = await api(`/api/products/${product.product_id}/my-orders`);
        const orders = data.orders || [];
        if (!orders.length) {
          panel.style.display = "none";
          return;
        }
        panel.style.display = "";
        list.innerHTML = orders.map(order => `
          <div class="order-card">
            <strong>${escapeHTML(product.title)}</strong>
            <div class="meta">订单编号：${escapeHTML(order.order_no || "-")}</div>
            <div>实付款：¥${escapeHTML(order.purchase_amount || "0.00")} · 贡献值：${escapeHTML(order.contribution_points || 0)}</div>
            <div>审核状态：${escapeHTML(orderStatusLabel(order.status))} · 提交时间：${escapeHTML(dateOnly(order.created_at))}</div>
            ${order.proof_link ? `<div><a href="${escapeHTML(order.proof_link)}" target="_blank" rel="noreferrer">查看购买凭证</a></div>` : ""}
          </div>
        `).join("");
      } catch {
        panel.style.display = "none";
      }
    }
    function surveyStep(name, animated = true) {
      const steps = Array.from(document.querySelectorAll(".survey-step"));
      const current = steps.find(step => step.classList.contains("active"));
      const next = steps.find(step => step.dataset.step === name);
      if (!next || current === next) return;
      if (surveyTransitionTimer) clearTimeout(surveyTransitionTimer);
      steps.forEach(step => step.classList.remove("leaving"));
      if (current && animated) {
        current.classList.add("leaving");
        surveyTransitionTimer = setTimeout(() => {
          steps.forEach(step => {
            step.classList.toggle("active", step === next);
            step.classList.remove("leaving");
          });
          surveyTransitionTimer = null;
        }, 330);
        return;
      }
      steps.forEach(step => step.classList.toggle("active", step === next));
    }
    function setSurveyButtonActive(selector, value) {
      document.querySelectorAll(selector).forEach(btn => {
        const attr = Object.keys(btn.dataset).find(key => key.startsWith("survey"));
        btn.classList.toggle("active", attr && btn.dataset[attr] === value);
      });
    }
    function surveyStatus(message, type = "") {
      const el = document.getElementById("surveyStatus");
      el.textContent = message || "";
      el.className = `status ${type}`.trim();
    }
    function renderSurveyCertificate(survey) {
      if (!survey) return;
      currentSurvey = survey;
      const category = survey.product_category || survey.category || product?.category || "未分类";
      const createdAt = survey.updated_at || survey.created_at || new Date().toISOString();
      document.getElementById("certificateUserName").textContent = currentMember?.username || "会员";
      document.getElementById("certificateCategory").textContent = category;
      document.getElementById("certificateTime").textContent = commentDateTime(createdAt);
      document.getElementById("certificateNo").textContent = survey.certificate_no || "-";
      document.getElementById("surveyCertificateCard").classList.add("visible");
      surveyStatus("调查反馈已完成，证书已生成。", "ok");
    }
    async function loadProductSurvey() {
      if (!currentMember || !product) return;
      try {
        const data = await api(`/api/products/${product.product_id}/survey`);
        if (data.survey) {
          renderSurveyCertificate(data.survey);
        }
      } catch {
        // Survey is optional; keep the detail page usable if it fails.
      }
    }
    async function uploadCompetitorProof() {
      if (!product || !requireMemberAction("surveyStatus")) return;
      const input = document.getElementById("surveyCompetitorProofInput");
      const file = input.files?.[0];
      const status = document.getElementById("surveyCompetitorProofStatus");
      if (!file) {
        status.textContent = "请先选择其他同类产品的购物凭证截图。";
        status.className = "status error";
        return;
      }
      const form = new FormData();
      form.append("proof", file);
      status.textContent = "正在上传并识别竞争品牌购物凭证...";
      status.className = "status";
      document.getElementById("surveyCompetitorUploadBtn").disabled = true;
      try {
        const data = await api(`/api/products/${product.product_id}/survey/competitor-proof`, { method: "POST", body: form });
        pendingCompetitorProof = data;
        const detail = [
          data.order_no ? `订单编号：${data.order_no}` : "未识别到订单编号，也可以继续提交调查",
          data.purchase_amount ? `金额：¥${data.purchase_amount}` : ""
        ].filter(Boolean).join("；");
        status.textContent = `${data.message || "已上传。"}${detail ? " " + detail : ""}`;
        status.className = "status ok";
        surveyStep("live");
      } catch (error) {
        status.textContent = error.message;
        status.className = "status error";
      } finally {
        document.getElementById("surveyCompetitorUploadBtn").disabled = false;
      }
    }
    async function submitProductSurvey() {
      if (!product || !requireMemberAction("surveyStatus")) return;
      const payload = {
        liked: surveyState.liked,
        purchased_current: surveyState.purchased_current,
        experience: document.getElementById("surveyExperienceInput").value.trim(),
        preferred_product: document.getElementById("surveyPreferredInput").value.trim(),
        competitor_purchased: surveyState.competitor_purchased,
        competitor_proof_link: pendingCompetitorProof?.proof_link || "",
        competitor_order_no: pendingCompetitorProof?.order_no || "",
        competitor_purchase_amount: pendingCompetitorProof?.purchase_amount || "",
        would_watch_live: surveyState.would_watch_live
      };
      surveyStatus("正在提交调查反馈...");
      try {
        const data = await api(`/api/products/${product.product_id}/survey`, {
          method: "POST",
          body: JSON.stringify(payload)
        });
        renderSurveyCertificate(data.survey);
        document.getElementById("surveyCertificateCard").scrollIntoView({ behavior: "smooth", block: "center" });
      } catch (error) {
        surveyStatus(error.message, "error");
      }
    }
    function downloadSurveyCertificate() {
      if (!currentSurvey) {
        surveyStatus("请先完成调查反馈，再下载证书。", "error");
        return;
      }
      const canvas = document.createElement("canvas");
      canvas.width = 1200;
      canvas.height = 840;
      const ctx = canvas.getContext("2d");
      const category = currentSurvey.product_category || currentSurvey.category || product?.category || "未分类";
      const userName = currentMember?.username || "会员";
      const dateText = commentDateTime(currentSurvey.updated_at || currentSurvey.created_at || new Date().toISOString());
      const certNo = currentSurvey.certificate_no || "";
      const gradient = ctx.createLinearGradient(0, 0, 1200, 840);
      gradient.addColorStop(0, "#fff7df");
      gradient.addColorStop(.5, "#ffffff");
      gradient.addColorStop(1, "#eef5ff");
      ctx.fillStyle = gradient;
      ctx.fillRect(0, 0, 1200, 840);
      ctx.strokeStyle = "#c8a24a";
      ctx.lineWidth = 16;
      ctx.strokeRect(42, 42, 1116, 756);
      ctx.strokeStyle = "rgba(31,94,255,.18)";
      ctx.lineWidth = 4;
      ctx.strokeRect(74, 74, 1052, 692);
      ctx.fillStyle = "#c01845";
      ctx.beginPath();
      ctx.arc(600, 166, 54, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = "#fff";
      ctx.font = "bold 34px Microsoft YaHei, Arial";
      ctx.textAlign = "center";
      ctx.fillText("奖", 600, 178);
      ctx.fillStyle = "#172033";
      ctx.font = "bold 54px Microsoft YaHei, Arial";
      ctx.fillText("产品开发支持荣誉证书", 600, 285);
      ctx.font = "24px Microsoft YaHei, Arial";
      ctx.fillStyle = "#4a5263";
      ctx.fillText(`感谢 ${userName} 对小凤一家产品研发的认真支持`, 600, 375);
      ctx.fillText("你的反馈会进入产品选择、直播卖点和竞品分析流程。", 600, 420);
      ctx.font = "bold 30px Microsoft YaHei, Arial";
      ctx.fillStyle = "#172033";
      ctx.fillText(`产品分类：${category}`, 600, 510);
      ctx.fillText("小凤一家", 600, 570);
      ctx.font = "22px Microsoft YaHei, Arial";
      ctx.fillStyle = "#697386";
      ctx.fillText(`时间：${dateText}`, 600, 650);
      ctx.fillText(`证书编号：${certNo}`, 600, 690);
      const link = document.createElement("a");
      link.download = `产品开发支持荣誉证书-${category}-${certNo || Date.now()}.png`;
      link.href = canvas.toDataURL("image/png");
      link.click();
    }
    async function submitCommentScreenshot() {
      if (!product || !requireMemberAction("commentScreenshotStatus")) return;
      const fileInput = document.getElementById("commentScreenshotInput");
      const status = document.getElementById("commentScreenshotStatus");
      const selectedFile = commentScreenshotPond?.getFiles?.()[0]?.file || fileInput.files?.[0];
      if (!selectedFile) {
        status.textContent = "请先选择一张评论截图。";
        status.className = "status error";
        return;
      }
      const form = new FormData();
      form.append("screenshot", selectedFile);
      form.append("note", "");
      status.textContent = "正在上传截图...";
      status.className = "status";
      document.getElementById("submitCommentScreenshotBtn").disabled = true;
      try {
        const data = await api(`/api/products/${product.product_id}/comment-screenshots`, { method: "POST", body: form });
        status.textContent = data.message || "截图已提交，等待管理员识别录入。";
        status.className = "status ok";
        if (commentScreenshotPond) {
          commentScreenshotPond.removeFiles();
        } else {
          fileInput.value = "";
        }
        updateCommentScreenshotClearButton(false);
      } catch (error) {
        status.textContent = error.message;
        status.className = "status error";
      } finally {
        document.getElementById("submitCommentScreenshotBtn").disabled = false;
      }
    }
    function updateCommentScreenshotClearButton(forceVisible) {
      const clearBtn = document.getElementById("clearCommentScreenshotBtn");
      const hasFile = typeof forceVisible === "boolean"
        ? forceVisible
        : !!(commentScreenshotPond?.getFiles?.().length || document.getElementById("commentScreenshotInput").files?.length);
      clearBtn.style.display = hasFile ? "inline-flex" : "none";
    }
    function initCommentScreenshotUploader() {
      const input = document.getElementById("commentScreenshotInput");
      const status = document.getElementById("commentScreenshotStatus");
      if (!window.FilePond) {
        status.textContent = "上传组件加载失败，仍可点击选择图片后提交。";
        input.addEventListener("change", () => updateCommentScreenshotClearButton());
        return;
      }
      if (window.FilePondPluginImagePreview) {
        FilePond.registerPlugin(FilePondPluginImagePreview);
      }
      commentScreenshotPond = FilePond.create(input, {
        allowMultiple: false,
        credits: false,
        instantUpload: false,
        storeAsFile: true,
        acceptedFileTypes: ["image/png", "image/jpeg", "image/webp"],
        maxFiles: 1,
        labelIdle: "拖拽评论截图到这里，或 <span class='filepond--label-action'>点击选择图片</span>",
        labelFileTypeNotAllowed: "只能上传 JPG、PNG 或 WebP 图片",
        fileValidateTypeLabelExpectedTypes: "支持 JPG、PNG、WebP",
        labelMaxFileSizeExceeded: "图片太大",
        labelTapToCancel: "点按取消",
        labelTapToRetry: "点按重试",
        labelTapToUndo: "点按撤回",
        labelButtonRemoveItem: "移除",
        imagePreviewHeight: 180
      });
      commentScreenshotPond.on("addfile", (error) => {
        if (error) {
          status.textContent = "图片读取失败，请换一张截图。";
          status.className = "status error";
          return;
        }
        status.textContent = "截图已选择，确认预览无误后点击提交截图。";
        status.className = "status ok";
        updateCommentScreenshotClearButton(true);
      });
      commentScreenshotPond.on("removefile", () => {
        status.textContent = "先选择截图，确认预览无误后再提交。";
        status.className = "status";
        updateCommentScreenshotClearButton(false);
      });
    }
    function initPurchaseProofUploader() {
      const input = document.getElementById("purchaseProofInput");
      const status = document.getElementById("purchaseProofStatus");
      if (!window.FilePond) {
        input.addEventListener("change", () => {
          if (input.files?.length) analyzePurchaseProof(input.files[0]);
          else resetPurchaseProofResult();
        });
        return;
      }
      if (window.FilePondPluginImagePreview) {
        FilePond.registerPlugin(FilePondPluginImagePreview);
      }
      purchaseProofPond = FilePond.create(input, {
        allowMultiple: false,
        credits: false,
        instantUpload: false,
        storeAsFile: true,
        acceptedFileTypes: ["image/png", "image/jpeg", "image/webp"],
        maxFiles: 1,
        labelIdle: "拖拽购买凭证截图到这里，或 <span class='filepond--label-action'>点击选择图片</span>",
        labelFileTypeNotAllowed: "只能上传 JPG、PNG 或 WebP 图片",
        fileValidateTypeLabelExpectedTypes: "支持 JPG、PNG、WebP",
        labelMaxFileSizeExceeded: "图片太大",
        labelTapToCancel: "点按取消",
        labelTapToRetry: "点按重试",
        labelTapToUndo: "点按撤回",
        labelButtonRemoveItem: "移除",
        imagePreviewHeight: 160
      });
      purchaseProofPond.on("addfile", (error) => {
        if (error) {
          status.textContent = "图片读取失败，请换一张带订单编号的购买截图。";
          status.className = "status error";
          return;
        }
        const selectedFile = purchaseProofPond.getFiles?.()[0]?.file;
        analyzePurchaseProof(selectedFile);
      });
      purchaseProofPond.on("removefile", () => {
        resetPurchaseProofResult();
      });
    }
    function filteredDetailComments() {
      const q = document.getElementById("detailReviewSearch").value.trim().toLowerCase();
      const rank = document.getElementById("detailRankSelect").value;
      return detailComments.filter(c => {
        const score = String(c.rank_score || "");
        const scoreNum = Number(c.rank_score) || 0;
        if (rank === "low" && !(scoreNum > 0 && scoreNum <= 3)) return false;
        if (rank !== "all" && rank !== "low" && score !== rank) return false;
        if (detailRiskOnly && !isRiskReview(c)) return false;
        if (q) {
          const haystack = [c.content, c.sku, c.user_name, c.comment_time, c.price].join(" ").toLowerCase();
          if (!haystack.includes(q)) return false;
        }
        return true;
      });
    }
    async function loadDetailComments() {
      document.getElementById("detailReviewStatus").textContent = "正在读取评价...";
      try {
        const data = await api(`/api/products/${product.product_id}/comments`);
        detailComments = data.comments || [];
      } catch {
        detailComments = [];
      }
      renderDetailComments();
    }
    function renderDetailComments() {
      const total = detailComments.length;
      const textCount = detailComments.filter(c => String(c.content || "").trim()).length;
      const lowCount = detailComments.filter(c => {
        const n = Number(c.rank_score) || 0;
        return n > 0 && n <= 3;
      }).length;
      const riskCount = detailComments.filter(isRiskReview).length;
      document.getElementById("detailMetrics").innerHTML = [
        ["评价样本", total],
        ["有文字", textCount],
        ["3星及以下", lowCount],
        ["风险提及", riskCount]
      ].map(([label, value]) => `<div class="metric"><strong>${value}</strong><span>${label}</span></div>`).join("");

      const rankCounts = countBy(detailComments, c => c.rank_score);
      const rankOrder = ["5", "4", "3", "2", "1", "11", "15"];
      document.getElementById("detailRatingBars").innerHTML = rankOrder.filter(r => rankCounts[r]).map(r => {
        const count = rankCounts[r];
        const cls = Number(r) <= 3 ? "low" : "";
        return `<div class="bar-row"><div>${r}星</div><div class="bar ${cls}"><span style="width:${pct(count, total)}%"></span></div><div>${count}</div></div>`;
      }).join("") || `<div class="status">暂无评分数据</div>`;

      const skuRows = Object.entries(countBy(detailComments, c => c.sku)).sort((a,b) => b[1] - a[1]).slice(0, 8);
      const maxSku = skuRows[0]?.[1] || 1;
      document.getElementById("detailSkuBars").innerHTML = skuRows.map(([sku, count]) => {
        return `<div class="bar-row"><div>${count}条</div><div><div style="margin-bottom:6px">${escapeHTML(sku)}</div><div class="bar"><span style="width:${Math.round(count / maxSku * 100)}%"></span></div></div><div></div></div>`;
      }).join("") || `<div class="status">暂无规格评价</div>`;

      const rows = filteredDetailComments();
      document.getElementById("detailReviewStatus").textContent = total ? `当前显示 ${rows.length} 条，评价样本 ${total} 条` : "暂无评价数据";
      document.getElementById("detailReviewBody").innerHTML = rows.slice(0, 500).map(c => {
        const score = Number(c.rank_score) || 0;
        const cls = score > 0 && score <= 3 ? "low" : "";
        return `<tr>
          <td>${escapeHTML(commentDateTime(c.comment_time))}</td>
          <td><span class="rank-badge ${cls}">${escapeHTML(c.rank_score || "-")}星</span></td>
          <td class="comment-text">${escapeHTML(c.content || "")}</td>
          <td>${escapeHTML(c.sku || "-")}</td>
          <td>${c.price ? `¥${escapeHTML(c.price)}` : "-"}</td>
          <td>${commentUserHTML(c)}</td>
        </tr>`;
      }).join("");
    }
    async function loadJustOneImportProgress() {
      const status = document.getElementById("justOneImportStatus");
      if (!currentMember || currentMember.role !== "admin") return;
      try {
        const data = await api(`/api/admin/products/${product.product_id}/comments/import-progress`);
        justOneImportProgress = data.progress || null;
        if (justOneImportProgress) {
          status.textContent = `评论导入进度：下次从第 ${justOneImportProgress.next_page} 页开始；累计调用 ${justOneImportProgress.total_api_calls} 次，新增 ${justOneImportProgress.total_inserted} 条，重复/空 ${justOneImportProgress.total_duplicates} 条。`;
          status.className = "status";
        }
      } catch (error) {
        status.textContent = `评论导入进度读取失败：${error.message}`;
        status.className = "status error";
      }
    }
    async function importJustOneComments() {
      const status = document.getElementById("justOneImportStatus");
      if (!currentMember || currentMember.role !== "admin") {
        status.textContent = "只有管理员可以一键录入评论。";
        status.className = "status error";
        return;
      }
      if (!justOneImportProgress) await loadJustOneImportProgress();
      const nextPage = justOneImportProgress?.next_page || 1;
      pendingJustOneProductId = product.product_id;
      status.textContent = "等待确认是否立即录入。";
      document.getElementById("justOneConfirmText").textContent =
        `是否立即录入？本次默认扫描100条评论，将从第 ${nextPage} 页开始继续录入，接口可能产生费用0.5元。确认后才会开始调用。`;
      document.getElementById("justOneConfirmModal").classList.add("visible");
    }
    async function runJustOneCommentsImport() {
      const status = document.getElementById("justOneImportStatus");
      const importBtn = document.getElementById("importJustOneCommentsBtn");
      importBtn.disabled = true;
      importBtn.textContent = "录入中...";
      status.textContent = "正在自动录入评论，默认扫描100条，预计需要10-30秒，请勿重复点击。";
      status.className = "status";
      try {
        const data = await api(`/api/admin/products/${pendingJustOneProductId || product.product_id}/comments/import-justoneapi`, {
          method: "POST",
          body: JSON.stringify({ limit: 100 })
        });
        justOneImportProgress = data.progress || justOneImportProgress;
        status.textContent = `导入完成：从第 ${data.start_page} 页开始，扫描 ${data.scanned} 条，新增 ${data.inserted} 条，重复/空 ${data.duplicates} 条，接口调用 ${data.api_calls} 次；下次从第 ${data.next_page} 页开始，贡献 +${data.points}`;
        status.className = "status ok";
        pendingJustOneProductId = null;
        await loadDetailComments();
        await loadJustOneImportProgress();
      } catch (error) {
        status.textContent = error.message;
        status.className = "status error";
        pendingJustOneProductId = null;
      } finally {
        importBtn.disabled = false;
        importBtn.textContent = "继续录入100条评论";
      }
    }
    function closeJustOneConfirm() {
      document.getElementById("justOneConfirmModal").classList.remove("visible");
    }
    async function init() {
      try {
        initCommentScreenshotUploader();
        initPurchaseProofUploader();
        await loadMember();
        await loadProduct();
      } catch (error) {
        document.getElementById("detailTitle").textContent = error.message;
        document.getElementById("detailReviewStatus").textContent = error.message;
        document.getElementById("detailReviewStatus").className = "status error";
      }
    }

    document.getElementById("bottomLikeBtn").addEventListener("click", toggleLikeCurrentProduct);
    document.getElementById("backPageBtn").addEventListener("click", () => {
      window.location.href = "/index.html#products";
    });
    document.getElementById("deleteProductBtn").addEventListener("click", deleteCurrentProduct);
    document.getElementById("bottomProofBtn").addEventListener("click", () => togglePurchaseProofBox(true));
    document.getElementById("bottomReviewBtn").addEventListener("click", openCommentScreenshotBox);
    document.getElementById("submitPurchaseProofBtn").addEventListener("click", submitPurchaseProof);
    document.getElementById("submitCommentScreenshotBtn").addEventListener("click", submitCommentScreenshot);
    document.getElementById("clearCommentScreenshotBtn").addEventListener("click", () => {
      if (commentScreenshotPond) commentScreenshotPond.removeFiles();
      document.getElementById("commentScreenshotInput").value = "";
      updateCommentScreenshotClearButton(false);
      document.getElementById("commentScreenshotStatus").textContent = "先选择截图，确认预览无误后再提交。";
      document.getElementById("commentScreenshotStatus").className = "status";
    });
    document.getElementById("detailReviewSearch").addEventListener("input", renderDetailComments);
    document.getElementById("detailRankSelect").addEventListener("change", renderDetailComments);
    document.getElementById("detailRiskOnly").addEventListener("click", event => {
      detailRiskOnly = !detailRiskOnly;
      event.currentTarget.classList.toggle("primary", detailRiskOnly);
      renderDetailComments();
    });
    document.getElementById("importJustOneCommentsBtn").addEventListener("click", importJustOneComments);
    document.getElementById("confirmJustOneImportBtn").addEventListener("click", () => {
      closeJustOneConfirm();
      runJustOneCommentsImport();
    });
    document.getElementById("cancelJustOneImportBtn").addEventListener("click", closeJustOneConfirm);
    document.getElementById("closeJustOneConfirmBtn").addEventListener("click", closeJustOneConfirm);
    document.getElementById("justOneConfirmModal").addEventListener("click", event => {
      if (event.target.id === "justOneConfirmModal") closeJustOneConfirm();
    });
    document.getElementById("closeMemberLoginPromptBtn").addEventListener("click", closeMemberLoginPrompt);
    document.getElementById("cancelMemberLoginPromptBtn").addEventListener("click", closeMemberLoginPrompt);
    document.getElementById("goMemberLoginBtn").addEventListener("click", goMemberLogin);
    document.getElementById("memberLoginPromptModal").addEventListener("click", event => {
      if (event.target.id === "memberLoginPromptModal") closeMemberLoginPrompt();
    });
    document.querySelectorAll("[data-survey-like]").forEach(btn => {
      btn.addEventListener("click", () => {
        if (!requireMemberAction("surveyStatus")) return;
        surveyState.liked = btn.dataset.surveyLike;
        setSurveyButtonActive("[data-survey-like]", surveyState.liked);
        if (surveyState.liked === "like") surveyStep("purchased");
        else surveyStep("preferred");
      });
    });
    document.querySelectorAll("[data-survey-purchased]").forEach(btn => {
      btn.addEventListener("click", () => {
        if (!requireMemberAction("surveyStatus")) return;
        surveyState.purchased_current = btn.dataset.surveyPurchased;
        setSurveyButtonActive("[data-survey-purchased]", surveyState.purchased_current);
        if (surveyState.purchased_current === "yes") {
          togglePurchaseProofBox(true);
          surveyStatus("可以上传购物凭证，也可以先继续完成调查。", "");
        }
        surveyStep("experience");
      });
    });
    document.getElementById("surveyExperienceNextBtn").addEventListener("click", () => {
      if (!requireMemberAction("surveyStatus")) return;
      const value = document.getElementById("surveyExperienceInput").value.trim();
      if (!value) {
        surveyStatus("请先分享一下你的真实感受。", "error");
        return;
      }
      surveyStatus("");
      surveyStep("live");
    });
    document.getElementById("surveyPreferredNextBtn").addEventListener("click", () => {
      if (!requireMemberAction("surveyStatus")) return;
      const value = document.getElementById("surveyPreferredInput").value.trim();
      if (!value) {
        surveyStatus("请填写你喜欢的同类型产品。", "error");
        return;
      }
      surveyStatus("");
      surveyStep("competitor");
    });
    document.querySelectorAll("[data-survey-competitor]").forEach(btn => {
      btn.addEventListener("click", () => {
        if (!requireMemberAction("surveyStatus")) return;
        surveyState.competitor_purchased = btn.dataset.surveyCompetitor;
        setSurveyButtonActive("[data-survey-competitor]", surveyState.competitor_purchased);
        document.getElementById("surveyCompetitorUploadBox").style.display = surveyState.competitor_purchased === "yes" ? "block" : "none";
        if (surveyState.competitor_purchased === "no") surveyStep("live");
      });
    });
    document.getElementById("surveyCompetitorUploadBtn").addEventListener("click", uploadCompetitorProof);
    document.getElementById("surveyCompetitorSkipBtn").addEventListener("click", () => surveyStep("live"));
    document.querySelectorAll("[data-survey-live]").forEach(btn => {
      btn.addEventListener("click", () => {
        if (!requireMemberAction("surveyStatus")) return;
        surveyState.would_watch_live = btn.dataset.surveyLive;
        setSurveyButtonActive("[data-survey-live]", surveyState.would_watch_live);
        submitProductSurvey();
      });
    });
    document.getElementById("downloadCertificateBtn").addEventListener("click", downloadSurveyCertificate);
    init();
  