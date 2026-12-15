FROM node:20-slim

# Install system dependencies required for Baileys/Node
RUN apt-get update && apt-get install -y \
    git \
    python3 \
    make \
    g++ \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy package files
COPY package*.json ./

# Install dependencies
RUN npm install --production

# Copy source code
COPY src ./src

# Create sessions and persistent deduplication data directories owned by non-root node user
RUN mkdir -p /app/sessions /app/data && chown -R node:node /app

# Switch to non-root user
USER node

# Expose port
EXPOSE 3000

# Start server
CMD ["npm", "start"]
