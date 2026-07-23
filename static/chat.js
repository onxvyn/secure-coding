"use strict";

document.addEventListener("DOMContentLoaded", function () {
  var chat = document.getElementById("chat");
  if (!chat || typeof io !== "function") {
    return;
  }

  var mode = chat.dataset.chatMode;
  var receiverId = chat.dataset.receiverId || null;
  var messages = document.getElementById("messages");
  var input = document.getElementById("chat-input");
  var sendButton = document.getElementById("chat-send");
  var status = document.getElementById("chat-status");
  var socket = io();

  function setStatus(message) {
    status.textContent = message;
  }

  function appendMessage(data) {
    var emptyMessage = document.getElementById("empty-chat-message");
    if (emptyMessage) {
      emptyMessage.remove();
    }
    var item = document.createElement("li");
    item.dataset.messageId = data.message_id;

    var sender = document.createElement("strong");
    sender.textContent = data.username;
    item.appendChild(sender);
    item.appendChild(document.createTextNode(": " + data.content));
    messages.appendChild(item);
    messages.scrollTop = messages.scrollHeight;
  }

  socket.on("connect", function () {
    setStatus("채팅 서버에 연결되었습니다.");
    if (mode === "private" && receiverId) {
      socket.emit("join_private_chat", { receiver_id: receiverId }, function (result) {
        if (!result || !result.ok) {
          setStatus("1대1 채팅에 연결할 수 없습니다.");
        }
      });
    }
  });

  socket.on("connect_error", function () {
    setStatus("채팅 서버 연결이 거부되었습니다.");
  });

  socket.on("disconnect", function () {
    setStatus("채팅 서버 연결이 종료되었습니다.");
  });

  socket.on("chat_message", function (data) {
    appendMessage(data);
  });

  function sendMessage() {
    var content = input.value.trim();
    if (!content || content.length > 500) {
      setStatus("메시지는 1자 이상 500자 이하여야 합니다.");
      return;
    }

    var eventName = mode === "private" ? "send_private_message" : "send_global_message";
    var payload = { content: content };
    if (mode === "private") {
      payload.receiver_id = receiverId;
    }
    socket.emit(eventName, payload, function (result) {
      if (result && result.ok) {
        input.value = "";
        setStatus("");
      } else if (result && result.error === "rate_limited") {
        setStatus("메시지를 너무 빠르게 보내고 있습니다. 잠시 후 다시 시도해 주세요.");
      } else {
        setStatus("메시지를 전송할 수 없습니다.");
      }
    });
  }

  sendButton.addEventListener("click", sendMessage);
  input.addEventListener("keydown", function (event) {
    if (event.key === "Enter") {
      event.preventDefault();
      sendMessage();
    }
  });
});
