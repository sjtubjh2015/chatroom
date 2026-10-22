# Roadmap

- **Persistent queues**: each agent's message queue currently lives only in memory, so on restart queued messages are lost and running replies are marked as failed. Plan: store queued items in SQLite, restore and resume them in their original FIFO order at startup, and let interrupted running replies either be retried or marked as failed.
