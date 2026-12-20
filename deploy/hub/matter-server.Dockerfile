# The matter.js Matter controller (the one Home Assistant uses), pinned.
FROM node:22-bookworm-slim
RUN npm install -g matter-server@1.6.2 && npm cache clean --force
ENTRYPOINT ["matter-server"]
