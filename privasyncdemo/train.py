import asyncio
import json
import logging
import io
import os
import base64
import websockets
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer
from torch.utils.data import Dataset, DataLoader

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# dataset and tokenizer
class TextDataset(Dataset):
    def __init__(self, texts, tokenizer, max_length=32):
        self.tokenizer = tokenizer
        self.encodings = tokenizer(texts, truncation=True, max_length=max_length, padding="max_length", return_tensors="pt")

    def __len__(self):
        return len(self.encodings.input_ids)

    def __getitem__(self, idx):
        item = {key: val[idx].clone().detach() for key, val in self.encodings.items()}
        item["labels"] = item["input_ids"].clone()
        return item

# weight serialization
def serialize_weights(state_dict):
    buffer = io.BytesIO()
    torch.save(state_dict, buffer)
    return base64.b64encode(buffer.getvalue()).decode('utf-8')

# training loop
async def train_locally(model, tokenizer, dataset_text, epochs=3):
    logger.info("Preparing dataset and tokenizer...")
    if not dataset_text or not dataset_text.strip():
        logger.warning("Not enough text data to train! Returning existing weights.")
        return model.state_dict()
        
    texts = [t.strip() for t in dataset_text.split('.') if len(t.strip()) > 5]
    if len(texts) == 0:
        texts = [dataset_text]
        
    dataset = TextDataset(texts, tokenizer, max_length=32)
    dataloader = DataLoader(dataset, batch_size=4, shuffle=True)
    
    optimizer = torch.optim.Adam(model.parameters(), lr=5e-5)
    
    device = torch.device("mps" if torch.backends.mps.is_available() else "cuda" if torch.cuda.is_available() else "cpu")
    logger.info(f"Training on device: {device}")
    
    model.to(device)
    model.train()
    
    logger.info(f"Starting local fine-tuning for {epochs} epochs...")
    
    for epoch in range(1, epochs + 1):
        total_loss = 0
        for batch in dataloader:
            input_ids = batch["input_ids"].to(device)
            attention_mask = batch["attention_mask"].to(device)
            labels = batch["labels"].to(device)
            
            optimizer.zero_grad()       
            outputs = model(input_ids=input_ids, attention_mask=attention_mask, labels=labels)
            loss = outputs.loss
            
            loss.backward()        
            optimizer.step()           
            
            total_loss += loss.item()
            await asyncio.sleep(0)     
            
        avg_loss = total_loss / len(dataloader)
        logger.info(f"Epoch {epoch}/{epochs} completed. Average Loss: {avg_loss:.4f}")
        
    logger.info("Local training complete.")
    
    model.to('cpu')
    return model.state_dict()

# websocket pipeline
async def connect_and_train():
    config_path = "config.json"
    
    try:
        with open(config_path, "r") as f:
            config = json.load(f)
        os.remove(config_path) # deletes jwt immediately
        logger.info(f"Successfully loaded configuration. Deleted {config_path} for security.")
    except Exception as e:
        logger.error(f"Error handling config (Did you download the bundle?): {e}")
        return

    jwt_token = config.get("jwt")
    dataset_text = config.get("data")
    
    logger.info("Initializing DistilGPT-2 architecture and tokenizer...")
    tokenizer = AutoTokenizer.from_pretrained("distilgpt2")
    tokenizer.pad_token = tokenizer.eos_token
    model = AutoModelForCausalLM.from_pretrained("distilgpt2")
    
    ws_url = "ws://localhost:8000/ws/train" 
    logger.info(f"Connecting to Central Server at {ws_url}...")
    
    try:
        async with websockets.connect(ws_url, max_size=500_000_000, ping_interval=20, ping_timeout=20) as websocket: 
            logger.info("Authenticating with server...")
            await websocket.send(json.dumps({"type": "auth", "token": jwt_token}))
            
            logger.info("Waiting for server to select us for training...")
            
            # selection logic and download weights
            receiving_weights = False
            global_chunks = {}
            total_global_chunks = 0
            
            while True:
                response_str = await websocket.recv()
                response = json.loads(response_str)
                
                msg_type = response.get("type")
                
                if msg_type == "rejected":
                    logger.warning("Server rejected connection or we are not selected for this round.")
                    return
                elif msg_type == "selected":
                    logger.info("Selected for training! Waiting to receive global model weights...")
                    receiving_weights = True
                elif msg_type == "global_weights_chunk" and receiving_weights:
                    chunk_idx = response.get("chunk_index")
                    total_global_chunks = response.get("total_chunks")
                    chunk_data = response.get("data")
                    
                    global_chunks[chunk_idx] = chunk_data
                    
                    if (len(global_chunks) % 50 == 0) or (len(global_chunks) == total_global_chunks):
                        logger.info(f"Received chunk {len(global_chunks)}/{total_global_chunks}")
                        
                    if len(global_chunks) == total_global_chunks:
                        logger.info("All global weight chunks received! Assembling...")
                        break
            
            # assemble the received chunks
            if global_chunks:
                ordered_chunks = [global_chunks[i] for i in range(total_global_chunks)]
                b64_global_weights = "".join(ordered_chunks)
                logger.info("Deserializing global weights...")
                
                raw_bytes = base64.b64decode(b64_global_weights)
                buffer = io.BytesIO(raw_bytes)
                global_state_dict = torch.load(buffer, map_location=torch.device('cpu'), weights_only=True)
                
                model.load_state_dict(global_state_dict)
                logger.info("Successfully loaded global model weights!")
            
            # local training
            updated_state_dict = await train_locally(model, tokenizer, dataset_text, epochs=3)
            
            # upload local weights
            logger.info("Serializing and chunking updated weights (This may take a moment for 330MB)...")
            b64_weights = serialize_weights(updated_state_dict)
            chunk_size = 1024 * 1024 # 1mb chunks
            chunks = [b64_weights[i:i+chunk_size] for i in range(0, len(b64_weights), chunk_size)]
            
            logger.info(f"Sending weights in {len(chunks)} chunks...")
            for index, chunk_data in enumerate(chunks):
                await websocket.send(json.dumps({
                    "type": "weights_chunk",
                    "round": 1, 
                    "chunk_index": index,
                    "total_chunks": len(chunks),
                    "data": chunk_data
                }))
                await asyncio.sleep(0.05) 
                
            # waiting for completion
            while True:
                response_str = await websocket.recv()
                response = json.loads(response_str)
                if response.get("type") == "round_complete":
                    logger.info("Server acknowledged weights. Round complete.")
                    torch.save(model.state_dict(), "local_model.pt")
                    logger.info("Saved final model to local_model.pt")
                    break
                elif response.get("type") == "rejected":
                    logger.warning("Server rejected our uploaded chunks.")
                    break

    except Exception as e:
        logger.error(f"Connection error: {e}")

if __name__ == "__main__":
    asyncio.run(connect_and_train())
